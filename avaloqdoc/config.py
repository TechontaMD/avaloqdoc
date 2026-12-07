"""Configuration loading (YAML → typed dataclasses)."""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from avaloqdoc.state import root_key

DEFAULT_CONFIG_PATH = Path("config/avaloq.yaml")


# The docs.avaloq.com login chain (verified 2026-09-14/25); `auth.auth_host_markers` overrides.
_DEFAULT_AUTH_MARKERS = ["cloudflareaccess.com", "auth.service.avaloq.com", "/cdn-cgi/access/"]


class ConfigError(ValueError):
    """Raised when the YAML is missing required keys or has bad values."""


@dataclass(frozen=True)
class SiteConfig:
    name: str
    description: str
    base_url: str
    seeds: list[str]
    allow: list[re.Pattern[str]]
    deny: list[re.Pattern[str]]
    max_pages: int
    max_depth: int
    delay_seconds: float
    delay_jitter: float
    backoff_initial_s: float
    backoff_max_s: float
    max_throttle_stops: int
    max_consecutive_errors: int
    max_relogins_per_run: int
    max_run_minutes: float
    wait_until: str
    render_wait_ms: int
    page_timeout_ms: int
    keep_fragment: bool
    drop_query: bool
    fetch_mode: str
    follow_links: bool


@dataclass(frozen=True)
class FlareConfig:
    roots: list[str]
    sections: list[str]
    exclude_sections: list[str]  # TOC sections never crawled and never built


@dataclass(frozen=True)
class ExtractConfig:
    content_selectors: list[str]
    strip_selectors: list[str]
    title_selectors: list[str]
    breadcrumb_selector: str | None
    min_content_chars: int


@dataclass(frozen=True)
class AuthConfig:
    profile_dir: Path
    login_url: str
    auth_host_markers: list[str]
    username_selector: str
    password_selector: str
    submit_selector: str
    otp_selector: str
    username_env: str
    password_env: str
    totp_secret_env: str
    interactive_timeout_s: int
    verify_timeout_s: float
    browser_channel: str | None
    storage_state: Path


@dataclass(frozen=True)
class PathsConfig:
    raw_dir: Path
    state_file: Path
    log_dir: Path


@dataclass(frozen=True)
class OutputConfig:
    output_dir: Path
    pages_dir: str
    page_ext: str
    write_full: bool
    link_base: str
    skip_crumbs: list[str]
    section_depth: int
    index_max_entries: (
        int  # cap per llms.txt; a larger index is split by breadcrumb level (0 = off)
    )


@dataclass(frozen=True)
class SearchConfig:
    index_file: str  # file name of the search index inside output_dir
    tokenizer: str  # FTS5 tokenizer; changing it rebuilds the index on the next build
    weight_title: float  # BM25 column weights, applied when a query runs
    weight_path: float
    weight_body: float
    snippet_tokens: int  # length of the matching excerpt shown per result
    limit: int  # results per query unless `--limit` says otherwise


@dataclass(frozen=True)
class Config:
    root: Path
    site: SiteConfig
    flare: FlareConfig
    extract: ExtractConfig
    auth: AuthConfig
    paths: PathsConfig
    output: OutputConfig
    search: SearchConfig


def _req(d: dict[str, Any], key: str, section: str) -> Any:
    if key not in d:
        raise ConfigError(f"missing `{section}.{key}`")
    return d[key]


def _whole_number(value: Any, key: str) -> int:
    """An integer as written: 12.7, true and "5" are mistakes, not 12, 1 and 5."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"`{key}` must be a whole number, got {value!r}")
    return value


def _names(value: Any, key: str) -> list[str]:
    """A YAML list of section names. A bare string is an error, not a list of characters."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ConfigError(f'`{key}` must be a list of strings, for example ["Payments"]')
    return list(value)


_MAX_WEIGHT = 1000  # far above any useful weight; huge values make every score the same
_INDEX_FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_WINDOWS_DEVICES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def _number(value: Any, key: str) -> float:
    """A search weight: a number from 0 to `_MAX_WEIGHT`; true and "5" are mistakes."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ConfigError(f"`{key}` must be a number, got {value!r}")
    if not 0 <= value <= _MAX_WEIGHT:
        raise ConfigError(f"`{key}` must be between 0 and {_MAX_WEIGHT}, got {value!r}")
    return float(value)


_SEARCH_KEYS = frozenset({"index_file", "tokenizer", "weights", "snippet_tokens", "limit"})


def _check_tokenizer(tokenizer: str) -> None:
    """Let SQLite say whether it knows the FTS5 tokenizer, now rather than after a crawl.

    It must also find a word it was given: `unicode61 categories ''` is accepted by SQLite
    and splits every text into nothing, so every search on such an index found nothing.
    """
    quoted = tokenizer.replace("'", "''")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(f"CREATE VIRTUAL TABLE probe USING fts5(x, tokenize = '{quoted}')")
        conn.execute("INSERT INTO probe(x) VALUES ('probe text')")
        found = conn.execute("SELECT count(*) FROM probe WHERE probe MATCH '\"probe\"'").fetchone()
    except sqlite3.Error as exc:
        if "no such module" in str(exc):
            return  # this Python has no FTS5 at all; `build` and `search` say so
        raise ConfigError(f"`search.tokenizer` {tokenizer!r} is not usable: {exc}") from exc
    finally:
        conn.close()
    if not found[0]:
        raise ConfigError(
            f"`search.tokenizer` {tokenizer!r} is not usable: it does not find the word "
            '"probe" in the text "probe text"'
        )


def _compile(patterns: list[str], section: str) -> list[re.Pattern[str]]:
    out = []
    for pat in patterns:
        try:
            out.append(re.compile(pat))
        except re.error as exc:
            raise ConfigError(f"invalid regex in `{section}`: {pat!r} ({exc})") from exc
    return out


def load_config(path: Path | str = DEFAULT_CONFIG_PATH, root: Path | None = None) -> Config:
    """Load and validate the YAML config.

    Relative paths inside the file are resolved against `root` (default: the
    directory containing the `config/` folder, i.e. the project root).
    """
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    root = (root or path.resolve().parent.parent).resolve()
    try:
        with path.open(encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping, not {type(raw).__name__}")
    try:
        return _build(raw, root)
    except ConfigError:
        raise
    except (TypeError, ValueError) as exc:  # int()/float() etc. on a bad value
        raise ConfigError(f"invalid value in {path}: {exc}") from exc


def _build(raw: dict[str, Any], root: Path) -> Config:
    s = raw.get("site") or {}
    e = raw.get("extract") or {}
    q = raw.get("search")
    if q is None:
        q = {}
    if not isinstance(q, dict):
        raise ConfigError("`search` must be a mapping (index_file, tokenizer, weights, ...)")
    unknown_search = sorted(str(k) for k in set(q) - _SEARCH_KEYS)
    if unknown_search:
        raise ConfigError(
            f"`search` has unknown keys {unknown_search}; use " + ", ".join(sorted(_SEARCH_KEYS))
        )
    f = raw.get("flare") or {}
    a = raw.get("auth") or {}
    kc = a.get("keycloak") or {}
    p = raw.get("paths") or {}
    o = raw.get("output") or {}

    def rp(value: str) -> Path:
        return (root / value).resolve()

    site = SiteConfig(
        name=_req(s, "name", "site"),
        description=s.get("description", ""),
        base_url=_req(s, "base_url", "site").rstrip("/"),
        seeds=list(_req(s, "seeds", "site")),
        allow=_compile(
            s.get("allow") or [f"^{re.escape(_req(s, 'base_url', 'site'))}"], "site.allow"
        ),
        deny=_compile(s.get("deny") or [], "site.deny"),
        max_pages=int(s.get("max_pages", 5000)),
        max_depth=int(s.get("max_depth", 12)),
        delay_seconds=float(s.get("delay_seconds", 1.0)),
        delay_jitter=float(s.get("delay_jitter", 1.0)),
        backoff_initial_s=float(s.get("backoff_initial_s", 30)),
        backoff_max_s=float(s.get("backoff_max_s", 600)),
        max_throttle_stops=int(s.get("max_throttle_stops", 5)),
        max_consecutive_errors=int(s.get("max_consecutive_errors", 10)),
        max_relogins_per_run=int(s.get("max_relogins_per_run", 5)),
        max_run_minutes=float(s.get("max_run_minutes", 0)),
        wait_until=str(s.get("wait_until", "networkidle")),
        render_wait_ms=int(s.get("render_wait_ms", 300)),
        page_timeout_ms=int(s.get("page_timeout_ms", 45000)),
        keep_fragment=bool(s.get("keep_fragment", False)),
        drop_query=bool(s.get("drop_query", False)),
        fetch_mode=str(s.get("fetch_mode", "http")),
        follow_links=bool(s.get("follow_links", True)),
    )
    if site.fetch_mode not in {"http", "browser"}:
        raise ConfigError(f"site.fetch_mode invalid: {site.fetch_mode}")
    if site.wait_until not in {"load", "domcontentloaded", "networkidle", "commit"}:
        raise ConfigError(f"site.wait_until invalid: {site.wait_until}")
    if not site.seeds:
        raise ConfigError("site.seeds must contain at least one URL")
    if site.delay_seconds < 0 or site.delay_jitter < 0:
        raise ConfigError("site.delay_seconds and site.delay_jitter must be >= 0")
    if site.backoff_initial_s <= 0 or site.backoff_max_s < site.backoff_initial_s:
        raise ConfigError("site.backoff_max_s must be >= site.backoff_initial_s > 0")
    if site.max_throttle_stops < 1 or site.max_consecutive_errors < 1:
        raise ConfigError("site.max_throttle_stops and site.max_consecutive_errors must be >= 1")
    if site.max_run_minutes < 0:
        raise ConfigError("site.max_run_minutes must be >= 0 (0 = no limit)")
    if site.max_relogins_per_run < 1:
        raise ConfigError("site.max_relogins_per_run must be >= 1")

    flare = FlareConfig(
        roots=_names(f.get("roots"), "flare.roots"),
        sections=_names(f.get("sections"), "flare.sections"),
        exclude_sections=_names(f.get("exclude_sections"), "flare.exclude_sections"),
    )

    spelled: dict[tuple[str, str, str], str] = {}
    for root_url in flare.roots:
        other = spelled.setdefault(root_key(root_url), root_url)
        if other != root_url or flare.roots.count(root_url) > 1:
            raise ConfigError(f"`flare.roots` lists the same root twice: {other} and {root_url}")

    extract = ExtractConfig(
        content_selectors=list(e.get("content_selectors") or ["main", "article", "body"]),
        strip_selectors=list(e.get("strip_selectors") or ["script", "style", "nav"]),
        title_selectors=list(e.get("title_selectors") or ["h1", "title"]),
        breadcrumb_selector=e.get("breadcrumb_selector") or None,
        min_content_chars=int(e.get("min_content_chars", 200)),
    )

    auth = AuthConfig(
        profile_dir=rp(a.get("profile_dir", "data/profile")),
        login_url=a.get("login_url", site.base_url + "/"),
        auth_host_markers=list(a.get("auth_host_markers") or _DEFAULT_AUTH_MARKERS),
        username_selector=kc.get("username_selector", "#username"),
        password_selector=kc.get("password_selector", "#password"),
        submit_selector=kc.get("submit_selector", "#kc-login"),
        otp_selector=kc.get("otp_selector", "#otp"),
        username_env=a.get("username_env", "AVALOQ_USERNAME"),
        password_env=a.get("password_env", "AVALOQ_PASSWORD"),
        totp_secret_env=a.get("totp_secret_env", "AVALOQ_TOTP_SECRET"),
        interactive_timeout_s=int(a.get("interactive_timeout_s", 600)),
        verify_timeout_s=float(a.get("verify_timeout_s", 30)),
        browser_channel=str(a.get("browser_channel") or "") or None,
        storage_state=rp(a.get("storage_state", "data/storage_state.json")),
    )
    if not auth.verify_timeout_s > 0:  # also rejects NaN
        raise ConfigError("auth.verify_timeout_s must be > 0")

    paths = PathsConfig(
        raw_dir=rp(p.get("raw_dir", "data/raw")),
        state_file=rp(p.get("state_file", "data/state.json")),
        log_dir=rp(p.get("log_dir", "data/logs")),
    )

    output = OutputConfig(
        output_dir=rp(o.get("output_dir", "output")),
        pages_dir=str(o.get("pages_dir", "pages")).strip("/"),
        page_ext=str(o.get("page_ext", ".md")),
        write_full=bool(o.get("write_full", False)),
        link_base=str(o.get("link_base", "") or ""),
        skip_crumbs=list(o.get("skip_crumbs") or ["Home"]),
        section_depth=max(1, int(o.get("section_depth", 1))),
        index_max_entries=_whole_number(
            o.get("index_max_entries", 800), "output.index_max_entries"
        ),
    )
    if output.index_max_entries < 0:
        raise ConfigError("output.index_max_entries must be >= 0 (0 = one index file, no cap)")

    weights = q.get("weights")
    if weights is None:
        weights = {}
    if not isinstance(weights, dict):
        raise ConfigError("`search.weights` must be a mapping with title, path and body")
    unknown = sorted(set(weights) - {"title", "path", "body"})
    if unknown:
        raise ConfigError(f"`search.weights` has unknown keys {unknown}; use title, path, body")
    search = SearchConfig(
        index_file=q.get("index_file", "index.sqlite"),
        tokenizer=q.get("tokenizer", "porter unicode61 remove_diacritics 2"),
        weight_title=_number(weights.get("title", 10.0), "search.weights.title"),
        weight_path=_number(weights.get("path", 5.0), "search.weights.path"),
        weight_body=_number(weights.get("body", 1.0), "search.weights.body"),
        snippet_tokens=_whole_number(q.get("snippet_tokens", 32), "search.snippet_tokens"),
        limit=_whole_number(q.get("limit", 20), "search.limit"),
    )
    name = search.index_file
    # Letters, digits, dot, dash, underscore: a name every file system takes, without a path.
    # With an extension, so that it cannot be the name of a section directory (`payments`).
    if (
        not isinstance(name, str)
        or not _INDEX_FILE_NAME.fullmatch(name)
        or name.endswith(".")
        or "." not in name
        or len(name) > 100  # with `-journal` it must stay under every file system's limit
        or name.split(".")[0].lower() in _WINDOWS_DEVICES
    ):
        raise ConfigError(
            "`search.index_file` must be a plain file name with an extension, of letters, "
            f"digits, `.`, `-`, `_`, at most 100 characters, such as index.sqlite; got {name!r}"
        )
    if name.lower() in {"llms.txt", "llms-full.txt"} or name.lower() == output.pages_dir.lower():
        raise ConfigError(f"`search.index_file` {name!r} is a name the output already uses")
    if name.lower().endswith(output.page_ext.lower()):
        raise ConfigError(
            f"`search.index_file` {name!r} ends like a page file ({output.page_ext}); `build` "
            "would take it for a stale page"
        )
    if not isinstance(search.tokenizer, str) or not search.tokenizer.strip():
        raise ConfigError("`search.tokenizer` must be an FTS5 tokenizer, for example unicode61")
    _check_tokenizer(search.tokenizer)
    if search.weight_title + search.weight_path + search.weight_body <= 0:
        raise ConfigError("`search.weights`: at least one of title, path, body must be above 0")
    if not 1 <= search.snippet_tokens <= 64:
        raise ConfigError("`search.snippet_tokens` must be between 1 and 64")
    if search.limit < 1:
        raise ConfigError("`search.limit` must be >= 1")

    return Config(
        root=root,
        site=site,
        flare=flare,
        extract=extract,
        auth=auth,
        paths=paths,
        output=output,
        search=search,
    )
