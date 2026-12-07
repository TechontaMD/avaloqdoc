"""Crawl the documentation site through an authenticated Playwright context.

Pages are fetched with the context's HTTP client (shares the login cookies,
no rendering) and revalidated with `If-Modified-Since`, so a re-run only
downloads what changed. Flare webhelp roots are expanded via their TOC files;
plain seeds and in-content links are followed breadth-first as well.
"""

from __future__ import annotations

import hashlib
import logging
import random
import signal
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from playwright.sync_api import BrowserContext, Page
from playwright.sync_api import Error as PlaywrightError

from avaloqdoc.auth import (
    AuthError,
    SiteUnavailable,
    ensure_logged_in,
    is_auth_redirect,
    is_throttled,
    retry_after_seconds,
)
from avaloqdoc.config import Config
from avaloqdoc.flare import (
    FlareAuthRedirect,
    FlareError,
    FlareThrottled,
    discover_toc,
    first_wanted,
    load_toc,
    normalize_sections,
    position_meta,
    select_position,
    stored_positions,
)
from avaloqdoc.state import State, root_key

log = logging.getLogger(__name__)


@dataclass
class CrawlStats:
    fetched: int = 0
    changed: int = 0
    unchanged: int = 0
    skipped: int = 0
    errors: int = 0
    roots_skipped: int = 0
    resumed: int = 0
    throttled: int = 0
    dropped: int = 0  # URLs given up on (errors, repeated throttles); root stays incomplete
    complete: bool = False
    # "" = ran to the end; else signal | throttled | errors | time budget | page limit
    stop_reason: str = ""


@dataclass
class Fetched:
    final_url: str
    status: int | None
    html: str | None  # None on 304
    content_type: str
    last_modified: str | None
    headers: dict[str, str] = field(default_factory=dict)


_MAX_URL_THROTTLES = 3  # throttle answers for one URL before it is dropped for this run


class _AuthDrop(Exception):
    """A URL still answers with the login chain although the session is fine: drop it for
    this run without treating it as site distress (no back-off, no consecutive-error count)."""


class _LoginNotStarted(Exception):
    """Raised by the crawler's `before_login` hook to keep `ensure_logged_in` from starting a
    login: the run began to stop, or its time budget ran out, while the session was being
    asked or while the hook was pausing."""


def normalize_url(
    href: str, base: str, *, keep_fragment: bool = False, drop_query: bool = False
) -> str | None:
    """Resolve `href` against `base` and canonicalise it; None if not http(s)."""
    href = href.strip()
    if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:")):
        return None
    absolute = urljoin(base, href)
    if not keep_fragment:
        absolute, _ = urldefrag(absolute)
    parts = urlsplit(absolute)
    if parts.scheme not in {"http", "https"}:
        return None
    netloc = parts.netloc.lower()
    if (parts.scheme, netloc.rsplit(":", 1)[-1]) in {("http", "80"), ("https", "443")}:
        netloc = netloc.rsplit(":", 1)[0]
    path = parts.path or "/"
    query = "" if drop_query else parts.query
    return urlunsplit((parts.scheme, netloc, path, query, parts.fragment))


def is_allowed(url: str, cfg: Config) -> bool:
    if not any(p.search(url) for p in cfg.site.allow):
        return False
    return not any(p.search(url) for p in cfg.site.deny)


def _norm(url: str, base: str, cfg: Config) -> str | None:
    return normalize_url(
        url, base, keep_fragment=cfg.site.keep_fragment, drop_query=cfg.site.drop_query
    )


def extract_links(html: str, base_url: str, cfg: Config) -> list[str]:
    """Unique, allowed, normalised links in document order."""
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        url = _norm(str(a["href"]), base_url, cfg)
        if url and url not in seen and is_allowed(url, cfg):
            seen.add(url)
            out.append(url)
    return out


def raw_path_for(url: str, cfg: Config) -> str:
    """Stable on-disk location for a URL's HTML, relative to the project root, written with
    forward slashes on every system: the manifest that stores it is carried between machines."""
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    return (cfg.paths.raw_dir / f"{digest}.html").relative_to(cfg.root).as_posix()


class Crawler:
    """BFS crawler bound to one authenticated context and one State manifest."""

    def __init__(self, cfg: Config, ctx: BrowserContext, page: Page, state: State) -> None:
        self.cfg = cfg
        self.ctx = ctx
        self.page = page
        self.state = state
        self._relogins = 0  # unattended re-logins so far this run (capped)
        self._auth_skipped_roots: set[str] = set()  # TOC files answered by the login chain
        self._stop = False
        self._queue: deque[tuple[str, int, dict[str, Any] | None]] = deque()
        self._seen: set[str] = set()
        self._sleep: Callable[[float], None] = time.sleep  # swapped in tests
        self._delay_s = cfg.site.delay_seconds  # raised for the rest of the run on throttle
        self._backoff_s = cfg.site.backoff_initial_s
        self._consecutive_throttles = 0
        self._consecutive_errors = 0
        self._url_throttles: dict[str, int] = {}
        self._paused_s = 0.0  # backoff time, excluded from the ETA
        self._deadline: float | None = None

    # ── pacing ──────────────────────────────────────────────────────────────

    def _pause(self) -> None:
        """Politeness sleep: base delay (possibly raised) plus random jitter."""
        self._sleep(self._delay_s + random.uniform(0, self.cfg.site.delay_jitter))

    def _back_off(self, wait: float | None, why: str) -> None:
        """Sleep `wait` (or the current exponential backoff), then grow both the backoff and
        the base delay for the rest of the run. The base delay never shrinks again; it is capped
        at `backoff_initial_s` so a run slows down but does not freeze."""
        site = self.cfg.site
        pause = max(0.0, wait if wait is not None else self._backoff_s)
        if self._deadline is not None:  # never sleep past the time budget
            pause = min(pause, max(0.0, self._deadline - time.monotonic()))
        self._backoff_s = min(self._backoff_s * 2, site.backoff_max_s)
        self._delay_s = max(self._delay_s, min(max(self._delay_s * 2, 1.0), site.backoff_initial_s))
        log.warning("%s; pausing %.0fs (base delay now %.1fs)", why, pause, self._delay_s)
        self._sleep(pause)
        self._paused_s += pause

    def _note_success(self) -> None:
        self._consecutive_throttles = 0
        self._consecutive_errors = 0
        self._backoff_s = self.cfg.site.backoff_initial_s

    def _time_up(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    # ── seeding ─────────────────────────────────────────────────────────────

    def _enqueue(self, url: str, depth: int, meta: dict[str, Any] | None) -> None:
        if url in self._seen or not is_allowed(url, self.cfg):
            return
        self._seen.add(url)
        self._queue.append((url, depth, meta))

    def _seed_flare_roots(
        self,
        started: str,
        force: bool,
        stats: CrawlStats,
        sections: list[str],
        excluded: list[str] | None = None,
    ) -> set[str]:
        """Seed the queue from each Flare TOC. Returns the roots seeded this run, i.e. the
        only ones whose `complete` flag this run may set. A root skipped because its stamp is
        unchanged keeps its flag, and one whose TOC failed to load is never marked complete.
        Topics under an `excluded` section are not queued and cannot come back through a link."""
        cfg = self.cfg
        excluded = excluded or []
        touched: set[str] = set()
        blocked_everywhere: set[str] = set()
        seeded: dict[tuple[str, str, str], str] = {}
        for root in cfg.flare.roots:
            if self._stop:
                break
            if root_key(root) in seeded:
                # `load_config` rejects this; a Config built another way may still carry it.
                log.warning(
                    "%s is the same root as %s; not crawled twice", root, seeded[root_key(root)]
                )
                continue
            seeded[root_key(root)] = root
            if self._time_up():
                self._halt(stats, "time budget")
                break
            opened, info = self._open_root(root, stats)
            if not opened:
                continue
            if info is None:
                log.warning("No Flare TOC script found on %s; crawling it as a plain seed", root)
                self._enqueue(root, 0, None)
                continue
            prev_key, prev = self._root_record(root)
            if (
                not force
                and info.stamp
                and prev.get("stamp") == info.stamp
                and prev.get("complete")
                and list(prev.get("sections") or []) == sections
                # a wider exclusion needs no fetch; a narrower one does
                and set(prev.get("exclude") or []) <= set(excluded)
            ):
                log.info("Publish stamp unchanged for %s (t=%s); skipping", root, info.stamp)
                stats.roots_skipped += 1
                # The TOC is not walked, so what is excluded comes from the last walk and,
                # for sections excluded since then, from the positions stored with each page.
                blocked_everywhere.update(prev.get("excluded_urls") or [])
                blocked_everywhere.update(self._stored_as_excluded(prev_key, excluded))
                continue
            entries = self._load_toc_politely(root, info, stats)
            if entries is None:
                # Without a TOC nothing of this root is queued from it. What the last walk
                # excluded stays blocked for this run, even if the list was narrowed since:
                # a topic that is wanted again is fetched by the next walk, whereas a link
                # would store it without a TOC position and `build` could not leave it out.
                blocked_everywhere.update(prev.get("excluded_urls") or [])
                blocked_everywhere.update(self._stored_as_excluded(prev_key, excluded))
                if self._stop:
                    break
                if root not in self._auth_skipped_roots:  # a login page is not a broken TOC
                    self._enqueue(root, 0, None)
                continue
            # One topic per URL: the TOC can list a URL at several positions and under several
            # spellings (`x.htm`, `x.htm?TocPath=...`, `x.htm#anchor`) that are one page. All
            # of them are gathered first, in TOC order, and the topic is judged once.
            by_url: dict[str, list[tuple[int, Any]]] = {}
            for e in entries:
                url = _norm(e.url, root, cfg)
                if url:
                    by_url.setdefault(url, []).extend(e.numbered_positions())
            kept = 0
            wanted: list[tuple[str, dict[str, Any]]] = []
            blocked: dict[str, list[Any]] = {}  # URL -> its TOC positions, all of them excluded
            for url, numbered in by_url.items():
                positions = [position for _, position in sorted(numbered, key=lambda n: n[0])]
                if first_wanted(positions, excluded) is None:
                    blocked[url] = positions  # excluded at every place the TOC lists it
                    continue
                chosen = select_position(positions, sections, excluded)
                if chosen is None:
                    continue  # outside the section filter, or only excluded positions inside it
                kept += 1
                meta = {"root": root, "stamp": info.stamp, **position_meta(chosen, positions)}
                wanted.append((url, meta))
            blocked_everywhere.update(blocked)
            # An excluded topic is not fetched, so its stored record (if this root owns one)
            # is told where the topic is listed now; `build` judges a page by that. Done per
            # URL and only here: a record of a wanted topic, or of another root, is not touched.
            for url, positions in blocked.items():
                record = self.state.pages.get(url)
                if record and record.get("root") and root_key(record["root"]) == root_key(root):
                    record.pop("toc_alt", None)
                    record.update(position_meta(positions[0], positions))
            if not sections and _norm(root, root, cfg) not in by_url:
                # The root page is not a topic of its own TOC (the usual case): crawl it as
                # the entry page. If the TOC does list it, it is a topic like any other and
                # was judged above: queued with its position, or left out as excluded.
                self._enqueue(root, 0, {"root": root, "stamp": info.stamp})
            for url, meta in wanted:
                self._enqueue(url, 0, meta)
            if sections:
                log.info("Section filter %s keeps %d of %d topics", sections, kept, len(entries))
            if blocked:
                log.info("Excluded sections %s leave out %d topics", excluded, len(blocked))
            if prev_key is not None and prev_key != root:
                del self.state.roots[prev_key]  # the same root under an older spelling
            self.state.roots[root] = {
                "toc_js": info.toc_js_url,
                "stamp": info.stamp,
                "entries": len(entries),
                "selected": kept,
                "sections": sections,
                "exclude": excluded,
                "excluded": len(blocked),
                "excluded_urls": sorted(blocked),
                "checked_at": started,
                "complete": False,
            }
            touched.add(root)
        # Applied only now: a URL that one root excludes may be wanted by another root, and the
        # root page itself must stay reachable. From here on a link to an excluded topic is
        # ignored (`_enqueue` skips what is in `_seen`); what is queued already stays queued.
        self._seen.update(blocked_everywhere)
        return touched

    def _root_record(self, root: str) -> tuple[str | None, dict[str, Any]]:
        """The manifest record of `root`, also if an earlier run spelled the URL differently."""
        if root in self.state.roots:
            return root, self.state.roots[root]
        key = root_key(root)
        for name, record in self.state.roots.items():
            if root_key(name) == key:
                return name, record
        return None, {}

    def _stored_as_excluded(self, root: str | None, excluded: list[str]) -> set[str]:
        """URLs of this root's stored pages that are excluded at every position they record."""
        if not excluded or root is None:
            return set()
        key = root_key(root)
        return {
            url
            for url, record in self.state.pages.items()
            if record.get("root")
            and root_key(record["root"]) == key
            and first_wanted(stored_positions(record), excluded) is None
        }

    def _open_root(self, root: str, stats: CrawlStats) -> tuple[bool, Any]:
        """Render a Flare root; `(False, None)` = logged as an error, skip it. An auth redirect
        gets one unattended re-login and a retry (same shape as `_fetch_http`)."""
        cfg = self.cfg
        for attempt in (1, 2):
            try:
                info = discover_toc(self.page, root, cfg.site.wait_until)
            except PlaywrightError as exc:
                log.error("Cannot open Flare root %s: %s", root, str(exc).splitlines()[0])
                stats.errors += 1
                return False, None
            if is_auth_redirect(self.page.url, cfg):
                if self._relogin(root, attempt):
                    continue
                stats.errors += 1
                return False, None  # root skipped this run, stays incomplete
            return True, info
        return False, None  # not reached

    def _load_toc_politely(self, root: str, info: Any, stats: CrawlStats) -> list | None:
        """`load_toc` with the same throttle handling as pages: back off and retry the root,
        stop the run after `max_throttle_stops` in a row. None = give up on this root.
        A login page in place of a TOC file (`FlareAuthRedirect`) gets one re-login and a
        retry; that counter is independent of the throttle budget."""
        cfg = self.cfg
        auth_attempts = 0
        while True:
            try:
                entries = load_toc(
                    self.ctx.request,
                    info,
                    pause=self._pause,
                    auth_redirect=lambda u: is_auth_redirect(u, cfg),
                )
            except FlareAuthRedirect:
                auth_attempts += 1
                if self._relogin(root, auth_attempts):
                    continue
                stats.errors += 1
                self._auth_skipped_roots.add(root)
                return None  # root skipped this run, stays incomplete
            except FlareThrottled as exc:
                stats.throttled += 1
                self._consecutive_throttles += 1
                if self._consecutive_throttles >= cfg.site.max_throttle_stops:
                    self._halt(stats, "throttled")
                    return None
                wait = retry_after_seconds(exc.headers, cfg.site.backoff_max_s)
                self._back_off(wait, f"Throttled loading TOC for {root} ({exc})")
                if self._time_up():
                    self._halt(stats, "time budget")
                    return None
                continue
            except (FlareError, PlaywrightError) as exc:
                log.error("TOC load failed for %s: %s", root, exc)
                stats.errors += 1
                return None
            self._note_success()
            return entries

    # ── main loop ───────────────────────────────────────────────────────────

    def run(
        self,
        max_pages: int | None = None,
        *,
        force: bool = False,
        sections: list[str] | None = None,
        max_minutes: float | None = None,
    ) -> CrawlStats:
        """Crawl; `sections` (breadcrumb names) restricts TOC topics, `force` ignores stamps,
        `max_minutes` (or `site.max_run_minutes`) caps wall-clock time; 0 = unlimited."""
        cfg = self.cfg
        limit = max_pages or cfg.site.max_pages
        budget = max_minutes if max_minutes is not None else cfg.site.max_run_minutes
        self._deadline = time.monotonic() + budget * 60 if budget and budget > 0 else None
        stats = CrawlStats()
        started = datetime.now(UTC).isoformat(timespec="seconds")
        cfg.paths.raw_dir.mkdir(parents=True, exist_ok=True)
        wanted = normalize_sections(sections if sections is not None else cfg.flare.sections)
        excluded = normalize_sections(cfg.flare.exclude_sections)

        follow = cfg.site.follow_links and not wanted  # TOC is authoritative for a section crawl
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

        def _request_stop(signum: int, _frame: object) -> None:
            if self._stop:  # second signal: stop immediately
                raise KeyboardInterrupt
            log.warning("Signal %d received; finishing current page, then saving state", signum)
            stats.stop_reason = "signal"
            self._stop = True

        # Handlers go in before TOC seeding: a signal (or a re-login) during the ~3 min of
        # TOC discovery must follow the same finish-save-exit contract as the page loop.
        for sig in previous:
            signal.signal(sig, _request_stop)
        touched_roots: set[str] = set()
        try:
            touched_roots = self._seed_flare_roots(started, force, stats, wanted, excluded)
            if not wanted:
                for seed in cfg.site.seeds:
                    url = _norm(seed, seed, cfg)
                    if url:
                        self._enqueue(url, 0, None)
            log.info("Queue seeded with %d URLs", len(self._queue))
            self._loop(limit, force, started, stats, follow)
        except SiteUnavailable as exc:  # a re-login could not be checked: resumable, not exit 2
            log.error("%s", exc)
            self._halt(stats, "site unavailable")
        except KeyboardInterrupt:
            log.warning("Interrupted hard; saving state")
            stats.stop_reason = stats.stop_reason or "signal"
            self._stop = True
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        if self._stop:
            log.warning(
                "Stopped (%s) after %d pages, %d queued; rerun to resume",
                stats.stop_reason,
                stats.fetched,
                len(self._queue),
            )
            self.state.save(cfg.paths.state_file)
            return stats
        # A root is complete only if every queued URL was fetched; dropped URLs (errors,
        # repeated throttles) keep it incomplete so the next run retries them.
        stats.complete = not self._queue and stats.dropped == 0
        for root in touched_roots:
            if root in self.state.roots:
                self.state.roots[root]["complete"] = stats.complete
        self.state.last_run = started
        self.state.save(cfg.paths.state_file)
        if self._queue:
            stats.stop_reason = "page limit"
            log.warning(
                "Stopped at page limit %d with %d URLs still queued", limit, len(self._queue)
            )
        elif stats.dropped:
            log.warning("%d URLs dropped this run; root(s) left incomplete", stats.dropped)
        return stats

    def _already_current(self, url: str, meta: dict[str, Any] | None, force: bool) -> bool:
        """True if this URL was fetched under the root's current publish stamp (resume)."""
        if force or not meta or not meta.get("stamp"):
            return False
        prev = self.state.pages.get(url)
        if not prev or prev.get("stamp") != meta["stamp"] or not prev.get("raw_path"):
            return False
        return (self.cfg.root / prev["raw_path"]).exists()

    def _loop(self, limit: int, force: bool, started: str, stats: CrawlStats, follow: bool) -> None:
        cfg = self.cfg
        t0 = time.monotonic()
        while self._queue and stats.fetched < limit and not self._stop:
            if self._time_up():
                self._halt(stats, "time budget")
                break
            url, depth, meta = self._queue.popleft()
            if self._already_current(url, meta, force):
                stats.resumed += 1
                # The page is not fetched again, but where the TOC lists it may have changed
                # (or the root is spelled differently in the config now): keep that current.
                _apply_meta(self.state.pages[url], meta)
                if follow and depth < cfg.site.max_depth:
                    html = self._read_raw(self.state.pages[url])
                    if html:
                        for link in extract_links(html, url, cfg):
                            self._enqueue(link, depth + 1, None)
                continue
            try:
                res = self._fetch(url)
            except _AuthDrop:
                stats.errors += 1
                stats.dropped += 1
                self._pause()
                continue
            if res is None or (
                res.status is not None
                and res.status >= 500
                and not is_throttled(res.status, res.headers, res.html)
            ):
                # Network failure or server error: keep the cached copy, retry next run, slow down.
                stats.errors += 1
                self._consecutive_errors += 1
                if self._consecutive_errors >= cfg.site.max_consecutive_errors:
                    self._queue.appendleft((url, depth, meta))
                    self._halt(stats, "errors")
                    break
                stats.dropped += 1
                self._back_off(None, f"Error {self._consecutive_errors} in a row on {url}")
                continue
            if is_throttled(res.status, res.headers, res.html):
                stats.throttled += 1
                self._consecutive_throttles += 1
                tries = self._url_throttles[url] = self._url_throttles.get(url, 0) + 1
                if self._consecutive_throttles >= cfg.site.max_throttle_stops:
                    self._queue.appendleft((url, depth, meta))
                    self._halt(stats, "throttled")
                    break
                if tries < _MAX_URL_THROTTLES:
                    self._queue.appendleft((url, depth, meta))  # same URL first, next time
                else:  # one page must not starve the run; it is retried next run
                    log.warning("Giving up on %s after %d throttle answers", url, tries)
                    stats.errors += 1
                    stats.dropped += 1
                wait = retry_after_seconds(res.headers, cfg.site.backoff_max_s)
                self._back_off(wait, f"Throttled (HTTP {res.status}) on {url}")
                continue
            self._note_success()
            stats.fetched += 1
            entry = self.state.pages.get(url, {})
            _apply_meta(entry, meta)
            entry["depth"] = depth
            entry["checked_at"] = started
            if meta and meta.get("stamp"):
                entry["stamp"] = meta["stamp"]

            if res.status == 304:
                stats.unchanged += 1
                html = self._read_raw(entry)
            elif res.status is not None and res.status >= 400:
                entry.update({"status": res.status, "fetched_at": started})
                entry.pop("raw_path", None)
                self.state.pages[url] = entry
                stats.skipped += 1
                log.warning("HTTP %s %s", res.status, url)
                continue
            elif "html" not in res.content_type or res.html is None:
                entry.update(
                    {"status": res.status, "fetched_at": started, "content_type": res.content_type}
                )
                entry.pop("raw_path", None)
                self.state.pages[url] = entry
                stats.skipped += 1
                continue
            else:
                html = res.html
                digest = hashlib.sha256(html.encode("utf-8")).hexdigest()
                raw_rel = raw_path_for(url, cfg)
                raw_abs = cfg.root / raw_rel
                changed = entry.get("hash") != digest or not raw_abs.exists()
                if changed:
                    raw_abs.write_text(html, encoding="utf-8", newline="\n")
                    stats.changed += 1
                else:
                    stats.unchanged += 1
                entry.update(
                    {
                        "final_url": res.final_url,
                        "status": res.status,
                        "hash": digest,
                        "fetched_at": started,
                        "raw_path": raw_rel,
                        "last_modified": res.last_modified,
                    }
                )
                if "title" not in entry or changed:
                    entry["title"] = _html_title(html) or entry.get("toc_title", "")
            self.state.pages[url] = entry

            if stats.fetched % 100 == 0 or stats.fetched == 1:
                rate = (time.monotonic() - t0 - self._paused_s) / stats.fetched
                eta_min = rate * min(len(self._queue), limit - stats.fetched) / 60
                log.info(
                    "[%d/%d] changed=%d unchanged=%d resumed=%d queue=%d eta=%.0fmin  %s",
                    stats.fetched,
                    limit,
                    stats.changed,
                    stats.unchanged,
                    stats.resumed,
                    len(self._queue),
                    eta_min,
                    url,
                )
            if html and follow and depth < cfg.site.max_depth:
                for link in extract_links(html, entry.get("final_url", url), cfg):
                    self._enqueue(link, depth + 1, None)
            if stats.fetched % 200 == 0:
                self.state.save(cfg.paths.state_file)
            self._pause()

    def _halt(self, stats: CrawlStats, reason: str) -> None:
        """Stop gracefully: the queue is left intact and state is saved by `run`."""
        log.warning("Stopping crawl: %s", reason)
        stats.stop_reason = reason
        self._stop = True

    # ── fetching ────────────────────────────────────────────────────────────

    def _read_raw(self, entry: dict[str, Any]) -> str | None:
        rel = entry.get("raw_path")
        if not rel:
            return None
        path = self.cfg.root / rel
        return path.read_text(encoding="utf-8") if path.exists() else None

    def _fetch(self, url: str) -> Fetched | None:
        if self.cfg.site.fetch_mode == "browser":
            return self._fetch_browser(url)
        return self._fetch_http(url)

    def _fetch_http(self, url: str) -> Fetched | None:
        cfg = self.cfg
        headers: dict[str, str] = {}
        prev = self.state.pages.get(url)
        if prev and prev.get("last_modified") and prev.get("raw_path"):
            if (cfg.root / prev["raw_path"]).exists():
                headers["If-Modified-Since"] = prev["last_modified"]
        for attempt in (1, 2):
            try:
                r = self.ctx.request.get(url, headers=headers, timeout=cfg.site.page_timeout_ms)
            except PlaywrightError as exc:
                log.error("GET failed (%s): %s", url, str(exc).splitlines()[0])
                return None
            if is_auth_redirect(r.url, cfg):
                if self._relogin(url, attempt):
                    continue
                raise _AuthDrop(url)
            ctype = r.headers.get("content-type", "").lower()
            hdrs = dict(r.headers)
            if r.status == 304:
                lm = prev.get("last_modified") if prev else None
                return Fetched(r.url, 304, None, ctype, lm, hdrs)
            html = r.text() if "html" in ctype and (r.status < 400 or r.status == 403) else None
            return Fetched(r.url, r.status, html, ctype, r.headers.get("last-modified"), hdrs)
        return None

    def _fetch_browser(self, url: str) -> Fetched | None:
        cfg = self.cfg
        for attempt in (1, 2):
            try:
                resp = self.page.goto(url, wait_until=cfg.site.wait_until)
            except PlaywrightError as exc:
                log.error("goto failed (%s): %s", url, str(exc).splitlines()[0])
                return None
            if cfg.site.render_wait_ms:
                self.page.wait_for_timeout(cfg.site.render_wait_ms)
            if is_auth_redirect(self.page.url, cfg):
                if self._relogin(url, attempt):
                    continue
                raise _AuthDrop(url)
            status = resp.status if resp else None
            ctype = (resp.headers.get("content-type", "") if resp else "text/html").lower()
            lm = resp.headers.get("last-modified") if resp else None
            hdrs = dict(resp.headers) if resp else {}
            return Fetched(self.page.url, status, self.page.content(), ctype, lm, hdrs)
        return None

    def _relogin(self, url: str, attempt: int) -> bool:
        """Unattended re-login after an auth redirect on `url`. Returns True when the caller
        should retry `url`. `attempt` 2 means the retry after a *verified* re-login still
        redirected: that URL (or root) is the problem, not the session, so it is dropped for
        this run (False) instead of ending a 12 h run. Raises `AuthError` when the per-run cap
        is reached or the login did not stick, `SiteUnavailable` when the site could not be
        checked; the manifest is saved before either leaves (2026-09-25: pages were orphaned).

        `ensure_logged_in` first asks whether the session still works. Everything that
        belongs to a real login only (the cap, the pause) is in the hook `before_real_login`,
        which it calls when it has found that a login is needed. A URL that is denied while
        the session works therefore costs no pause and is dropped even when the cap is
        reached, never `AuthError`."""
        cfg = self.cfg
        if attempt >= 2:
            log.error("Still redirected to the login chain after a re-login; dropping %s", url)
            return False
        if self._stop or self._time_up():  # do not start a browser login while stopping
            log.warning("Stopping; re-login for %s skipped", url)
            return False

        def before_real_login() -> None:
            """The browser is on the login page when this runs, so the pause is spent there."""
            if self._relogins >= cfg.site.max_relogins_per_run:
                raise AuthError(
                    f"Session lost at {url}; re-login limit of "
                    f"{cfg.site.max_relogins_per_run} reached"
                )
            if self._relogins:  # pace repeated logins like a throttle response, in the budget
                pause = cfg.site.backoff_initial_s
                if self._deadline is not None:
                    pause = min(pause, max(0.0, self._deadline - time.monotonic()))
                log.warning("Pausing %.0fs before re-login #%d", pause, self._relogins + 1)
                self._sleep(pause)
                self._paused_s += pause
            # A signal, or the budget's end, since `_relogin` was entered: during the session
            # check or during the pause.
            if self._stop or self._time_up():
                raise _LoginNotStarted

        log.warning("Session expired mid-crawl; attempting unattended re-login")
        try:
            performed = ensure_logged_in(
                self.page,
                cfg,
                interactive=False,
                until=self._deadline,
                min_interval_s=self._delay_s,
                before_login=before_real_login,
            )
        except _LoginNotStarted:
            log.warning("Stopping; re-login for %s skipped", url)
            return False
        except (AuthError, SiteUnavailable):
            self.state.save(cfg.paths.state_file)
            raise
        except PlaywrightError as exc:  # browser trouble during the login: not "run `login`"
            self.state.save(cfg.paths.state_file)
            raise SiteUnavailable(
                f"Browser error during re-login at {url}: {str(exc).splitlines()[0]}"
            ) from exc
        if performed is False:  # the session was fine: this URL is the problem, not the login
            log.error("Session still valid; %s is denied on its own; dropping it", url)
            return False
        self._relogins += 1
        return True


def _apply_meta(entry: dict[str, Any], meta: dict[str, Any] | None) -> None:
    """Put the TOC metadata of this run on a page record.

    `toc_alt` (the other TOC positions) is dropped when the run names a position and no
    others, and every TOC field is dropped when the run names none, so a record never keeps
    positions the TOC no longer has.
    """
    if not meta:
        return
    if "toc_path" not in meta:
        # Seeded from a root but not as a TOC topic (the root page): it has no position now.
        for key in ("toc_path", "toc_title", "toc_alt"):
            entry.pop(key, None)
    elif "toc_alt" not in meta:
        entry.pop("toc_alt", None)
    entry.update(meta)


def _html_title(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        return h1.get_text(" ", strip=True)
    return soup.title.get_text(" ", strip=True) if soup.title else ""
