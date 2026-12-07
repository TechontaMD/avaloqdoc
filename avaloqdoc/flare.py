"""MadCap Flare HTML5 webhelp support: discover and parse the TOC.

Flare ships the table of contents as JavaScript: `Data/Tocs/<name>.js` holds
the tree (node index → chunk number) and `Data/Tocs/<name>_Chunk<k>.js` map
node indices to topic paths and titles. Parsing these gives the complete page
list plus each page's ancestry, which the static HTML lacks (breadcrumbs and
side navigation are injected client-side).
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urldefrag, urljoin

if TYPE_CHECKING:  # annotations only: `search` uses this module without a browser installed
    from playwright.sync_api import APIRequestContext, Page

log = logging.getLogger(__name__)


class FlareError(RuntimeError):
    """TOC files missing or in an unexpected format."""


class FlareThrottled(FlareError):
    """The TOC root or a chunk answered 429/503: the site wants us to slow down."""

    def __init__(self, url: str, status: int, headers: dict[str, str]) -> None:
        super().__init__(f"HTTP {status} (throttled) fetching {url}")
        self.status = status
        self.headers = headers


class FlareAuthRedirect(FlareError):
    """A TOC request was answered by the login chain: the session expired mid-seeding."""

    def __init__(self, url: str) -> None:
        super().__init__(f"auth redirect to {url} while loading the TOC")
        self.url = url


@dataclass(frozen=True)
class TocInfo:
    root_url: str
    toc_js_url: str
    stamp: str  # value of the cache-busting `?t=` query; changes on every publish


@dataclass
class TocEntry:
    url: str
    title: str
    path: list[str] = field(default_factory=list)  # ancestor titles, root first
    # Further TOC positions of the same URL, as (ancestor titles, title). A topic can be
    # listed in several places; `url`/`title`/`path` describe the first one.
    alternates: list[tuple[list[str], str]] = field(default_factory=list, compare=False)
    # Where in the TOC each position was met (a running number over the whole tree), for
    # `positions()` in order. Topics with different spellings of one URL are merged by it.
    order: list[int] = field(default_factory=list, compare=False)

    def positions(self) -> list[tuple[list[str], str]]:
        """Every TOC position of this URL, the first one first."""
        return [(self.path, self.title), *self.alternates]

    def numbered_positions(self) -> list[tuple[int, tuple[list[str], str]]]:
        """`positions()` with the place in the TOC each one was met at."""
        positions = self.positions()
        order = self.order if len(self.order) == len(positions) else range(len(positions))
        return list(zip(order, positions, strict=True))


_DEFINE = re.compile(r"^\ufeff?\s*define\((.*)\)\s*;?\s*$", re.S)
_JS_KEYS = re.compile(r"([{,])([A-Za-z_]\w*):")
_QSTR = r"'(?:[^'\\]|\\.)*'"
_ENTRY = re.compile(
    r"'((?:[^'\\]|\\.)+)':\{i:\[([\d,]+)\],t:\[((?:"
    + _QSTR
    + r",?)*)\],b:\[((?:"
    + _QSTR
    + r",?)*)\]\}"
)
_QSTR_RE = re.compile(_QSTR)
_TOC_SRC = re.compile(r"Data/Tocs/([^/?]+)\.js(?:\?t=(\d+))?$")


_JS_ESC = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)")
_SIMPLE_ESC = {"n": "\n", "t": "\t", "r": "\r", "'": "'", '"': '"', "\\": "\\", "/": "/"}


def _unescape(s: str) -> str:
    """Decode JavaScript string escapes (\\', \\\\, \\uXXXX, \\xXX)."""

    def repl(m: re.Match[str]) -> str:
        esc = m.group(1)
        if esc[0] in "ux" and len(esc) > 1:
            return chr(int(esc[1:], 16))
        return _SIMPLE_ESC.get(esc, esc)

    return _JS_ESC.sub(repl, s)


# Characters that take no space on screen and carry no meaning in a title: soft hyphen,
# zero-width space, word joiner and the invisible operators, byte-order mark, and the
# directional marks (LRM, RLM, Arabic letter mark) and embeddings. Zero-width joiner and
# non-joiner are NOT here: they change how Persian, Indic scripts and emoji sequences are drawn.
_INVISIBLE = frozenset(
    "\u00ad\u061c\u180e\u200b\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2061\u2062\u2063\u2064\u2066\u2067\u2068\u2069\ufeff"
)
# Line and paragraph breaks that are not category Zs.
_BREAKS = frozenset("\t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\u2028\u2029")
_VISIBLE_SPACE = "\u1680"  # OGHAM SPACE MARK is category Zs but is drawn as a stroke
_SPACES = re.compile(" {2,}")


def clean_name(name: str) -> str:
    """A TOC title as plain, typeable text.

    The Flare TOC carries no-break spaces (`Lending &\u00a0Credit`) and zero-width spaces
    (`Client Relationship Management\u200b`). They look like ordinary names but do not
    compare equal to what a person types in `--section`, and they would end up in section
    headings and paths. Every blank Unicode space and every line break becomes one plain
    space, the invisible characters listed above are dropped, runs of spaces collapse and
    the ends are trimmed. A character that is drawn is never changed or dropped.
    """
    out = []
    for ch in name:
        if ch in _INVISIBLE:
            continue
        blank = ch in _BREAKS or (ch != _VISIBLE_SPACE and unicodedata.category(ch) == "Zs")
        out.append(" " if blank else ch)
    return _SPACES.sub(" ", "".join(out)).strip(" ")


def discover_toc(page: Page, root_url: str, wait_until: str) -> TocInfo | None:
    """Render the webhelp entry page and locate its (non-chunk) TOC script."""
    page.goto(root_url, wait_until=wait_until)
    srcs: list[str] = page.eval_on_selector_all(
        "script[src]", "els => els.map(e => e.getAttribute('src'))"
    )
    for src in srcs:
        m = _TOC_SRC.search(src or "")
        if m and "_Chunk" not in m.group(1):
            return TocInfo(root_url, urljoin(page.url, src.split("?")[0]), m.group(2) or "")
    return None


def parse_toc_root(text: str) -> tuple[int, str, dict[str, Any]]:
    """Return (numchunks, chunk prefix, tree) from a Flare TOC root file."""
    m = _DEFINE.match(text)
    if not m:
        raise FlareError("TOC root is not a define(...) module")
    body = m.group(1)
    nm = re.search(r"numchunks:(\d+)", body)
    pm = re.search(r"prefix:'([^']*)'", body)
    ti = body.find("tree:")
    if not (nm and pm and ti >= 0):
        raise FlareError("TOC root missing numchunks/prefix/tree")
    tree_src = body[ti + len("tree:") :].rstrip()
    if not tree_src.endswith("}"):
        raise FlareError("TOC tree not terminated")
    tree_src = tree_src[:-1]  # drop the brace closing the define({...}) object
    try:
        tree = json.loads(_JS_KEYS.sub(r'\1"\2":', tree_src))
    except json.JSONDecodeError as exc:
        raise FlareError(f"TOC tree is not parseable: {exc}") from exc
    return int(nm.group(1)), pm.group(1), tree


def parse_toc_chunk(text: str) -> dict[int, tuple[str, str]]:
    """Return {node index: (topic path, title)} from a Flare TOC chunk file.

    A topic linked from several TOC positions has parallel arrays:
    `i:[12,34],t:['Title','Title'],b:['','']`.
    """
    out: dict[int, tuple[str, str]] = {}
    for m in _ENTRY.finditer(text):
        path = _unescape(m.group(1))
        try:
            indices = [int(i) for i in m.group(2).split(",")]
        except ValueError as exc:
            raise FlareError(f"malformed TOC index list for {path!r}: {m.group(2)!r}") from exc
        titles = [clean_name(_unescape(t[1:-1])) for t in _QSTR_RE.findall(m.group(3))]
        for k, i in enumerate(indices):
            title = titles[k] if k < len(titles) else (titles[0] if titles else path)
            out[i] = (path, title or path)  # a title of only invisible characters
    return out


def build_entries(
    root_url: str, tree: dict[str, Any], nodes: dict[int, tuple[str, str]]
) -> list[TocEntry]:
    """Flatten the tree into entries with ancestor titles.

    A URL listed at several TOC positions yields one entry: the first position is the
    entry, the others are kept in `alternates`.
    """
    base = root_url.rsplit("/", 1)[0] + "/"
    entries: list[TocEntry] = []
    seen: dict[str, TocEntry] = {}
    unresolved = 0
    met = 0  # running number of resolved TOC nodes, in tree order

    def walk(children: list[dict[str, Any]], ancestors: list[str]) -> None:
        nonlocal unresolved, met
        for node in children:
            idx = node.get("i")
            resolved = nodes.get(idx) if isinstance(idx, int) else None
            if resolved is None:
                unresolved += 1
                title = "?"
            else:
                path, title = resolved
                if path.startswith(("http://", "https://")):
                    url = path
                else:
                    url = urljoin(base, path.lstrip("/"))
                url, _ = urldefrag(url)
                met += 1
                if url in seen:
                    seen[url].alternates.append((list(ancestors), title))
                    seen[url].order.append(met)
                else:
                    seen[url] = TocEntry(url=url, title=title, path=list(ancestors), order=[met])
                    entries.append(seen[url])
            walk(node.get("n") or [], [*ancestors, title])

    walk(tree.get("n") or [], [])
    if unresolved:
        log.warning("%d TOC nodes had no chunk entry", unresolved)
    return entries


PATH_SEP = ">"  # `--section "Technology > APIs > AMI Web Services"`; names may contain "/"


def normalize_sections(sections: list[str] | None) -> list[str]:
    """Lower-cased, de-duplicated, sorted section filter (empty = everything).

    A name containing `>` is a breadcrumb path; each level is trimmed so
    `"Technology > APIs"` and `"technology>apis"` are the same filter. Names go through
    `clean_name`, the same folding the TOC titles get.
    """
    out: set[str] = set()
    for s in sections or []:
        levels = [clean_name(x).lower() for x in s.split(PATH_SEP)]
        if not all(levels):
            # Dropping it silently would turn a typo into an unrestricted full crawl.
            raise FlareError(f"invalid section filter {s!r}: empty name or path level")
        out.add(f" {PATH_SEP} ".join(levels))
    return sorted(out)


def matches_sections(entry: TocEntry, sections: list[str]) -> bool:
    """True if no filter, or the entry sits under one of the wanted sections.

    A plain name matches any breadcrumb level or the title. A `>`-path must
    appear as consecutive levels of the entry's breadcrumb + title (anchored
    anywhere, so a leading manual name may be omitted).
    """
    if not sections:
        return True
    levels = [clean_name(x).lower() for x in [*entry.path, entry.title]]
    for sec in sections:
        want = [x.strip() for x in sec.split(PATH_SEP)]
        n = len(want)
        if any(levels[i : i + n] == want for i in range(len(levels) - n + 1)):
            return True
    return False


def is_excluded(path: list[str], title: str, excluded: list[str]) -> bool:
    """True if a topic sits under one of the `excluded` sections (a normalised filter).

    Same matching as `matches_sections`, but an empty filter excludes nothing.
    """
    return bool(excluded) and matches_sections(
        TocEntry(url="", title=title, path=list(path)), excluded
    )


def wanted_position(entry: TocEntry, excluded: list[str]) -> tuple[list[str], str] | None:
    """The first TOC position of `entry` that is not under an excluded section, or None.

    A topic is left out only if every place the TOC lists it is excluded. Otherwise it
    would depend on the order of the TOC whether a topic that is also listed under a wanted
    section gets crawled.
    """
    return first_wanted(entry.positions(), excluded)


Position = tuple[list[str], str]  # (ancestor titles, title): one place a topic is listed


def select_position(
    positions: list[Position], sections: list[str], excluded: list[str]
) -> Position | None:
    """The first of a topic's TOC positions that is inside the section filter and not excluded.

    Every position is tried, not only the first: whether a topic is crawled must not depend
    on which of its TOC positions happens to come first.
    """
    for path, title in positions:
        probe = TocEntry(url="", title=title, path=path)
        if matches_sections(probe, sections) and not is_excluded(path, title, excluded):
            return path, title
    return None


def stored_positions(record: dict[str, Any]) -> list[Position]:
    """The TOC positions kept in a manifest page record: the one in use first, then the others."""
    first: Position = (list(record.get("toc_path") or []), str(record.get("toc_title") or ""))
    others = [(list(path), str(title)) for path, title in record.get("toc_alt") or []]
    return [first, *others]


def first_wanted(positions: list[Position], excluded: list[str]) -> Position | None:
    """The first of `positions` that is not under an excluded section, or None."""
    for path, title in positions:
        if not is_excluded(path, title, excluded):
            return path, title
    return None


def position_meta(chosen: Position, positions: list[Position]) -> dict[str, Any]:
    """The manifest fields for a topic: the position in use and, if any, the other ones."""
    path, title = chosen
    others: list[list[Any]] = []
    for p, t in positions:
        if (p, t) != (path, title) and [p, t] not in others:  # each other position once
            others.append([p, t])
    meta: dict[str, Any] = {"toc_title": title, "toc_path": path}
    if others:
        meta["toc_alt"] = others
    return meta


def load_toc(
    request: APIRequestContext,
    info: TocInfo,
    pause: Callable[[], None] | None = None,
    auth_redirect: Callable[[str], bool] | None = None,
) -> list[TocEntry]:
    """Fetch TOC root + all chunks through the authenticated request context.
    `pause` (the crawler's politeness sleep) is called between requests. `auth_redirect`
    classifies a response URL as the login chain; a login page is otherwise indistinguishable
    from a broken TOC file (it is HTML, status 200) and must be reported as `FlareAuthRedirect`
    so the crawler can re-login instead of abandoning the root."""
    resp = request.get(info.toc_js_url)
    if auth_redirect and auth_redirect(resp.url):
        raise FlareAuthRedirect(resp.url)
    if resp.status in (429, 503):
        raise FlareThrottled(info.toc_js_url, resp.status, dict(resp.headers))
    if resp.status != 200:
        raise FlareError(f"HTTP {resp.status} fetching {info.toc_js_url}")
    numchunks, prefix, tree = parse_toc_root(resp.text())
    chunk_base = info.toc_js_url.rsplit("/", 1)[0] + "/"
    nodes: dict[int, tuple[str, str]] = {}
    for k in range(numchunks):
        url = f"{chunk_base}{prefix}{k}.js"
        if pause:
            pause()
        r = request.get(url)
        if auth_redirect and auth_redirect(r.url):
            raise FlareAuthRedirect(r.url)
        if r.status in (429, 503):
            raise FlareThrottled(url, r.status, dict(r.headers))
        if r.status != 200:
            raise FlareError(f"HTTP {r.status} fetching {url}")
        nodes.update(parse_toc_chunk(r.text()))
    entries = build_entries(info.root_url, tree, nodes)
    log.info(
        "TOC %s: %d chunks, %d topics", info.toc_js_url.rsplit("/", 1)[1], numchunks, len(entries)
    )
    return entries
