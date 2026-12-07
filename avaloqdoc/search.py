"""Page-level full-text search over the built pages (SQLite FTS5, BM25 ranking).

`build` and `index` keep `output/<search.index_file>` in step with the page files under
`output/<pages_dir>/`: one row per page holding its title, its breadcrumb path and its body as
plain text. The index is made from the page files alone, so a laptop that only received the
output can rebuild it (after a tokenizer change) without the crawl data.

`search` turns a question into an FTS5 query (every word that carries meaning, any of them
may match), ranks the pages with BM25 (title and path weighted above the body) and returns
for each hit its title, breadcrumb path, page file and a matching excerpt, so the reader can
pick a page without opening the candidates.

A golden query file (format: `docs/operations.md`, section 4.3) lists questions with the pages that
answer them; `evaluate` reports how often the right page is first or among the first five.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from types import TracebackType
from typing import Any

import yaml

from avaloqdoc.config import OutputConfig, SearchConfig
from avaloqdoc.flare import FlareError, TocEntry, matches_sections, normalize_sections
from avaloqdoc.llms import OutputError

log = logging.getLogger(__name__)

APPLICATION_ID = 0x41564451  # "AVDQ": how a file is recognised as an index this tool wrote
SCHEMA_VERSION = 1
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SIDECARS = ("-journal", "-wal", "-shm")  # files SQLite may keep next to a database
PATH_JOIN = " > "  # how `render_page` writes the breadcrumb levels in a page file

QUERY_TYPES = ("identifier", "concept")
QUERY_GAPS = ("small", "medium", "large")
_GOLDEN_KEYS = frozenset({"id", "type", "query", "expect", "section", "gap", "notes"})
EVAL_DEPTH = 20  # how far down the result list an evaluation looks for the expected page


class SearchError(RuntimeError):
    """The index cannot be built or queried; the message says what to do."""


# --------------------------------------------------------------------------- page files


@dataclass(frozen=True)
class PageRecord:
    """What the index holds about one page file."""

    file: str  # path below output/, with forward slashes: `pages/abs/atf/x.md`
    title: str
    url: str
    path: str  # breadcrumb levels joined with " > ", empty for a page without breadcrumbs
    body: str

    @property
    def digest(self) -> str:
        """Hash of everything indexed. The `Fetched:` date is not part of it: a build on
        another day rewrites every page file, and that must not re-index them all."""
        joined = "\0".join((self.title, self.url, self.path, self.body))
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# What `plain_text` takes out of a page body.
#
# A link is `[text](target)` or `![alt](target "title")` whose target starts with one of the
# schemes below: `build` makes every link target absolute, and the corpus has only http(s)
# and a few javascript: targets, so anything else in parentheses after a bracket is not a
# link (`handlers[i](key: value)` in code stays as it is). The target runs to its closing
# parenthesis on the same line and may hold blanks and balanced parentheses (`.../API
# JBOSS.htm`, `.../List (Task ID 66).htm`); with an unbalanced one (`...htm#(Optiona2)`) it
# ends at the first closing parenthesis. What follows the scheme is at most `_TARGET_MAX`
# characters: the pattern caps the number of its steps (a parenthesised group is one step,
# whatever its length), the length itself is checked where the pattern is used. The
# quantifiers are possessive, so a place where no target follows is given up in one pass.
_TARGET_MAX = 2000  # no real target is longer
_TARGET = re.compile(
    r"\([ \t]*<?(?i:https?://|ftp://|file://|mailto:|tel:|javascript:)"
    rf"((?:[^()\n]|\((?:[^()\n]|\([^()\n]*+\))*+\)){{0,{_TARGET_MAX}}}+(?=\))"
    rf"|[^)\n]{{0,{_TARGET_MAX}}}+(?=\)))\)"
)
# `(target "title")`. Tried only where a run of blanks starts, so that a target made of
# blanks costs one pass, not one for every blank.
_LINK_TITLE = re.compile(r"(?<![ \t])[ \t]++\"((?:[^\"\\\n]|\\.)*)\"[ \t]*$")
_ESCAPE = re.compile(r"\\(.)")
_BRACKET = re.compile(r"[\[\]\\]")
_NESTING_MAX = 8  # links within the text of a link; a page has two (an image in a link)
# The lines `extract` writes around the cells of a table that holds multi-line code.
_TABLE_LINE = re.compile(
    r"</?(?:table|tr|td|th)(?: (?:rowspan|colspan)=\"\d+\")*>(?:</(?:td|th)>)?"
)
# A fence as CommonMark defines it: three or more backticks or tildes, for backticks nothing
# after them on the line that holds a backtick (```` ``` ```` in a line is inline code, not
# a fence). It is closed by a line of the same character, at least as long, with nothing
# after it, indented at most three columns more than the opening fence. Two allowances beyond
# CommonMark, both because this code does not track list items: a list marker may stand
# before an opening fence (`- ```sql`), and an opening fence may be indented by any number of
# blanks or tabs (in a list item a fence is indented like the item's text; about 300 fences
# of the corpus are indented four columns or more). Only blanks and tabs indent: a line that
# starts with another white-space character (a no-break space, a form feed) is text.
_FENCE_OPEN = re.compile(r"([ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*)(?:(`{3,})[^`]*|(~{3,}).*)")
_FENCE_CLOSE = re.compile(r"([ \t]*)(`{3,}|~{3,})[ \t]*")

# A link found in a text: where it starts and ends, what it says, whether what it says begins
# and ends with words that are not part of the sentence around it (the alt text of an image,
# the title of a link), and how many links are nested in it.
_Piece = tuple[int, int, str, bool, bool, int]


def _splice(text: str, lo: int, hi: int, pieces: list[_Piece]) -> tuple[str, bool, bool]:
    """`text[lo:hi]` with each piece's range replaced by what it says.

    The alt text of an image gets a blank on either side where a word would otherwise touch
    it: `![Closed](x.gif)TASK_NAME` says "Closed TASK_NAME", not "ClosedTASK_NAME", and
    `[![Closed](x.gif)](a.htm)[Checking](b.htm)` says "Closed Checking". So does the title of
    a link, which is written after the link's text: `[go](a.htm "Elsewhere")next` says
    "go Elsewhere next". An image without alt text between two words keeps them apart too:
    `a![](i.png)icon` says "a icon", as on the rendered page.

    Also returns whether the result begins, and whether it ends, with such words.
    """
    parts: list[str] = []
    last = ""
    begins = False
    apart = False  # what was written last ends with an image's alt text or a link's title

    def write(chunk: str, apart_first: bool = False, apart_last: bool = False) -> None:
        nonlocal last, begins, apart
        if not chunk:
            if apart_last:  # an image without alt text stood here: the words around it stay apart
                apart = True
                begins = begins or not parts
            return
        if not parts:
            begins = begins or apart_first
        if (apart or apart_first) and _is_word_char(last) and _is_word_char(chunk[0]):
            parts.append(" ")
        parts.append(chunk)
        last = chunk[-1]
        apart = apart_last

    pos = lo
    for start, end, says, apart_first, apart_last, _ in pieces:
        write(text[pos:start])
        write(says, apart_first, apart_last)
        pos = end
    write(text[pos:hi])
    return "".join(parts), begins, apart


def _is_word_char(char: str) -> bool:
    return bool(char) and (char.isalnum() or char in "_$#")


def _strip_links(text: str) -> str:
    """`text` with every link reduced to what it says: its text, and its title if different.

    One pass over the brackets: each `]` is paired with the nearest open `[` (a backslash
    takes the next character out of play), and the pair is a link if a target follows it.
    The brackets inside the target of a link are not looked at: they are part of an address
    or a title, not text. Every bracket is looked at once and every link found is walked
    over once, so the time grows with the length of the text whatever the text holds. A link
    inside the text of a link (an image in a link) is reduced first.
    """
    open_at: list[tuple[int, bool]] = []  # each open `[`, and whether it starts an image
    done: list[_Piece] = []  # the links found so far that may still be inside another, in order
    settled: list[_Piece] = []  # links inside a pair that is nested too deep to be a link
    escaped = -1
    resume = 0  # where the target of the last link found ends
    for bracket in _BRACKET.finditer(text):
        at = bracket.start()
        if at < resume or at == escaped:
            continue
        char = text[at]
        if char == "\\":
            escaped = at + 1
            continue
        if char == "[":
            open_at.append((at, at > 0 and text[at - 1] == "!" and escaped != at - 1))
            continue
        if not open_at:
            continue
        opened, image = open_at.pop()
        target = _TARGET.match(text, at + 1)
        if target is None or len(target.group(1)) > _TARGET_MAX:
            continue
        first = len(done)
        while first and done[first - 1][0] > opened:
            first -= 1
        inner = done[first:]
        del done[first:]
        nesting = 1 + max((piece[5] for piece in inner), default=0)
        if nesting > _NESTING_MAX:
            # Not a link, and so nothing around it can be one: the links inside it are final.
            # One piece that replaces nothing stands for them, so that the pairs around this
            # one do not walk over them again.
            settled += inner
            done.append((opened, opened, "", False, False, nesting))
            continue
        says, apart_first, apart_last = _splice(text, opened + 1, at, inner)
        title = _LINK_TITLE.search(target.group(1))
        if title:
            words = _ESCAPE.sub(r"\1", title.group(1)).strip()
            if words and words != says.strip():
                if says.strip():
                    says = f"{says} {words}"
                else:  # the title is all the link says
                    says, apart_first = words, True
                apart_last = True
        if image or not says:  # an image, or a link that shows nothing, is not part of a word
            apart_first = apart_last = True
        start = opened - 1 if image else opened
        done.append((start, target.end(), says, apart_first, apart_last, nesting))
        resume = target.end()
    if settled:
        done = sorted(settled + done, key=lambda piece: piece[0])
    return _splice(text, 0, len(text), done)[0]


def plain_text(markdown: str) -> str:
    """The page body as it is indexed and shown in excerpts.

    Link targets and the HTML lines of a code table are taken out: they are not what the
    page says, and their words (`https`, `docs`, `htm`, `table`, `td`, every word of a linked
    file name) would otherwise count as matches. Everything else stays as written. A fenced
    code block is never touched: there a link or a table line is the page's content.
    """
    parts: list[str] = []  # in turn: text outside fences (links stripped), fenced code
    lines: list[str] = []
    fence: tuple[str, int] | None = None  # the open fence: its characters and its column

    def flush(code: bool) -> None:
        if lines:
            chunk = "\n".join(lines)
            parts.append(chunk if code else _strip_links(chunk))
            lines.clear()

    for line in markdown.split("\n"):  # not splitlines(): U+2028 and the like are text
        if fence is not None:
            lines.append(line)
            closing = _FENCE_CLOSE.fullmatch(line)
            if (
                closing
                and closing.group(2)[0] == fence[0][0]
                and len(closing.group(2)) >= len(fence[0])
                and len(closing.group(1)) <= fence[1] + 3
            ):
                flush(code=True)
                fence = None
            continue
        opening = _FENCE_OPEN.fullmatch(line)
        if opening:
            flush(code=False)
            fence = (opening.group(2) or opening.group(3), len(opening.group(1)))
            lines.append(line)
            continue
        if _TABLE_LINE.fullmatch(line.strip()):
            continue
        lines.append(line)
    flush(code=fence is not None)
    return "\n".join(parts).strip()


def parse_page(text: str) -> tuple[str, str, str, str] | None:
    """(title, url, path, markdown) of a page file written by `llms.render_page`, else None."""
    lines = text.split("\n", 6)
    if len(lines) < 5 or not lines[0].startswith("# ") or lines[1] != "":
        return None
    if not lines[2].startswith("Source: ") or not lines[3].startswith("Fetched: "):
        return None
    if lines[4].startswith("Path: ") and len(lines) > 5 and lines[5] == "":
        path, rest = lines[4][len("Path: ") :], lines[6:]
    elif lines[4] == "":
        path, rest = "", lines[5:]
    else:
        return None
    return lines[0][2:].strip(), lines[2][len("Source: ") :].strip(), path.strip(), "\n".join(rest)


def pages_root(out: OutputConfig) -> Path:
    return out.output_dir / out.pages_dir if out.pages_dir else out.output_dir


def page_name(path: PurePath, output_dir: PurePath) -> str:
    """The name of a page in the index: its path below the output directory, with forward
    slashes on every system. The index is carried between machines, and the results print
    this name as the `File:` to open."""
    return path.relative_to(output_dir).as_posix()


def page_files(out: OutputConfig) -> list[tuple[str, Path]]:
    """(name in the index, path) of every page file, in a fixed order.

    Only regular files: a symbolic link could pull text from outside the output in.
    """
    root = pages_root(out)
    found = []
    try:
        if not root.is_dir():
            return []
        for path in root.rglob(f"*{out.page_ext}"):
            if path.is_symlink() or not path.is_file():
                continue
            found.append((page_name(path, out.output_dir), path))
    except OSError as exc:  # a directory this user may not enter
        raise SearchError(f"cannot read the page files under {root} ({exc})") from exc
    return sorted(found)


def read_pages(out: OutputConfig) -> Iterator[PageRecord | str]:
    """Every page file as a record, or its name if the file is not a page this tool wrote."""
    for name, path in page_files(out):
        try:
            name.encode("utf-8")
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):  # unreadable, not UTF-8, or a name that is not text
            yield name.encode("utf-8", "backslashreplace").decode("utf-8")
            continue
        parsed = parse_page(text)
        if parsed is None:
            yield name
            continue
        title, url, crumbs, markdown = parsed
        yield PageRecord(name, title, url, crumbs, plain_text(markdown))


# --------------------------------------------------------------------------- index file

# What can be at the place of the index, judged without opening it as a database (opening can
# create or replay a journal next to the file). Every command decides from this one answer.
MISSING = "missing"
EMPTY = "empty"  # a regular file of no bytes: what a build leaves that was killed at once
OWN = "own"  # SQLite's magic and this tool's application id in the file header
OWN_WAL = "own, in WAL mode"  # the same, switched to a write-ahead log by another program
FOREIGN = "foreign"  # a regular file with something else in it
NOT_A_FILE = "not a file"  # a symbolic link, a directory, a device
UNREADABLE = "unreadable"  # this user may not look: no verdict on whose file it is
OWN_STATES = (OWN, OWN_WAL)

_DAMAGE = ("malformed", "not a database", "corrupt", "vtable constructor failed")
_NO_ACCESS = ("readonly", "unable to open", "permission denied")
_NO_TOKENIZER = "no such tokenizer"
_BUSY_SECONDS = 5.0  # how long a connection waits for another process to let go of the index


def index_path(out: OutputConfig, search: SearchConfig) -> Path:
    return out.output_dir / search.index_file


def index_state(path: Path) -> tuple[str, str]:
    """One of the seven states above for `path`, and for `UNREADABLE` the reason."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return MISSING, ""
    except OSError as exc:
        return UNREADABLE, str(exc)
    if not stat.S_ISREG(info.st_mode):
        return NOT_A_FILE, ""
    if info.st_size == 0:
        return EMPTY, ""
    try:
        with path.open("rb") as fh:
            head = fh.read(100)
    except OSError as exc:
        return UNREADABLE, str(exc)
    if head[:16] != _SQLITE_MAGIC or int.from_bytes(head[68:72], "big") != APPLICATION_ID:
        return FOREIGN, ""
    # Bytes 18 and 19 of the header are 1 for a rollback journal (what this tool uses), 2 for
    # a write-ahead log. SQLite cannot read a database in WAL mode without creating files
    # next to it, which `search` and `status` must not do. A write-ahead log that another
    # program left next to the index is read by SQLite whatever the header says.
    return (OWN_WAL if 2 in head[18:20] or _has_wal_file(path) else OWN), ""


def _has_wal_file(path: Path) -> bool:
    try:
        info = path.with_name(path.name + "-wal").lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def is_search_index(path: Path) -> bool:
    """True if `path` is a regular file that reads like an index this tool wrote."""
    return index_state(path)[0] in OWN_STATES


def index_sidecars(path: Path) -> list[Path]:
    """The journal files SQLite may have left next to the index `path`."""
    return [path.with_name(path.name + suffix) for suffix in _SIDECARS]


def _no_access(target: Path, reason: str, *, writing: bool) -> str:
    verb, able = ("write", "writable") if writing else ("read", "readable")
    return (
        f"cannot {verb} the search index {target} ({reason}): the file or its directory is "
        f"not {able} for this user; check the permissions"
    )


def sidecar_problem(target: Path, *, writing: bool, command: str = "index") -> str | None:
    """What is wrong at the names SQLite uses next to the index, or None.

    SQLite reads a file named like the index's journal as that journal, whatever it is. A
    symbolic link or a directory there is refused by every command: through a link the
    journal would be read from, written to and deleted outside the output directory. A
    journal this user may not read (to write the index: not read and write) is a permission
    problem of that file, and the message names it.
    """
    verb, able = ("write", "readable and writable") if writing else ("read", "readable")
    again = f"then run `avaloqdoc {command}`"
    for sidecar in index_sidecars(target):
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return _no_access(target, str(exc), writing=writing)
        if not stat.S_ISREG(info.st_mode):
            return (
                f"cannot {verb} the search index: {sidecar} is a symbolic link or not a file; "
                f"remove or rename it, {again}"
            )
        if info.st_nlink > 1:  # a hard link: SQLite would write into, or delete, another file
            return (
                f"cannot {verb} the search index: {sidecar} has another name (a hard link); "
                f"remove or rename it, {again}"
            )
        if not os.access(sidecar, os.R_OK | os.W_OK if writing else os.R_OK):
            return (
                f"cannot {verb} the search index {target}: {sidecar}, the file SQLite keeps "
                f"next to it, is not {able} for this user; check the permissions of that file"
            )
    return None


def require_fts5(tokenizer: str = "unicode61") -> None:
    """Say so now if this Python's SQLite cannot hold a search index with this tokenizer.

    The config is only loaded with a tokenizer this SQLite knows. Asked again here, so that
    "no such tokenizer" from an index can only be about the tokenizer the index was built
    with.
    """
    quoted = tokenizer.replace("'", "''")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(f"CREATE VIRTUAL TABLE probe USING fts5(x, tokenize = '{quoted}')")
    except sqlite3.Error as exc:
        if "no such module" in str(exc).lower():
            raise SearchError(_sqlite_message(Path(":memory:"), exc)) from exc
        raise SearchError(
            f"search.tokenizer {tokenizer!r} is not usable with this Python's SQLite ({exc}); "
            "set another tokenizer in the config"
        ) from exc
    finally:
        conn.close()


def check_index_target(out: OutputConfig, search: SearchConfig, command: str = "index") -> None:
    """Refuse to write the search index over anything that is not one.

    The target must be missing, an empty regular file or an index this tool wrote (a new file
    is marked as such before it is filled, see `_mark_as_own`). A symbolic link there, or
    where SQLite keeps its journal, would send the writes outside the output directory. A
    file this user may not read is not judged to be someone else's: that is a permission
    problem and is reported as one, and so is an index, a journal or a directory this user
    may not write.
    """
    require_fts5(search.tokenizer)
    target = index_path(out, search)
    blocked = sidecar_problem(target, writing=True, command=command)
    if blocked:
        raise OutputError(blocked)
    state, reason = index_state(target)
    again = f"then run `avaloqdoc {command}`"  # `build` wrote nothing yet: it has to run again
    if state == UNREADABLE:
        raise OutputError(_no_access(target, reason, writing=True))
    if state == NOT_A_FILE:
        raise OutputError(
            f"cannot write the search index: {target} is a symbolic link or not a file; "
            f"remove or rename it, {again}"
        )
    if state == FOREIGN:
        raise OutputError(
            f"cannot write the search index: {target} exists and is not a search index this "
            f"tool wrote; remove or rename it, or set search.index_file to another name, {again}"
        )
    # Found out now rather than after `build` has written every page.
    if state != MISSING and not os.access(target, os.W_OK):
        raise OutputError(_no_access(target, "the file is read-only", writing=True))
    if target.parent.is_dir() and not os.access(target.parent, os.W_OK):
        raise OutputError(_no_access(target, "the directory is read-only", writing=True))


def remove_index(out: OutputConfig, search: SearchConfig) -> bool:
    """Delete the search index and its journal files, if it is one this tool wrote.

    Not while another process is writing it: that process would lose its journal, and what
    it commits afterwards would go into a file that no longer has a name. So the write lock
    is taken first and held while the files are unlinked. (Windows refuses to delete a file
    that is open, also through this connection: there the lock is given up and the deletion
    tried again, and Windows itself refuses it while any other process has the file open, a
    reader included.) The connection must open the file
    that `index_state` judged and never create one (`mode=rw`), and the lock must be on the
    file that still carries the name: a second remover that opened the file before the first
    one unlinked it gets its lock on a file without a name, and must not go on to delete
    the first one's new file (round 6). Any answer from SQLite other than "locked" lets the
    deletion go on: a file too damaged to open cannot be in use either.
    """
    target = index_path(out, search)
    if index_state(target)[0] not in OWN_STATES:
        return False
    inode = _inode(target)
    conn = None
    try:
        try:
            conn = _connect_existing(target, write=True)
            conn.execute("BEGIN IMMEDIATE")
        except (sqlite3.Error, UnicodeDecodeError) as exc:
            if _is_busy(exc):
                raise SearchError(_sqlite_message(target, exc, writing=True)) from exc
        _same_file(target, inode)
        try:
            try:
                target.unlink()
            except PermissionError:
                # Windows does not delete a file that is open, not even through the
                # connection that holds the lock here (WinError 32, first seen 2026-10-02).
                # The lock is given up and the deletion tried once more. There that is safe:
                # while any other process has the file open, Windows refuses this deletion
                # too, which is the protection the lock gives elsewhere. Where the refusal
                # has another reason (no right to write the directory), it is simply repeated.
                if conn is None:
                    raise
                conn.close()
                conn = None
                target.unlink()
            for sidecar in index_sidecars(target):
                if sidecar.is_file() and not sidecar.is_symlink():
                    sidecar.unlink()
        except FileNotFoundError as exc:
            raise SearchError(_replaced(target)) from exc
        except OSError as exc:  # no permission; on Windows also: another process has it open
            raise SearchError(
                f"cannot delete the search index {target} ({exc}); check that this user may "
                "write the directory and that no other avaloqdoc process is using the index"
            ) from exc
    finally:
        if conn is not None:
            conn.close()  # nothing was written: no journal to roll back or delete
    return True


def _connect_existing(target: Path, *, write: bool) -> sqlite3.Connection:
    """A connection to the file at `target` as it is: created if missing it is not."""
    mode = "rw" if write else "ro"
    try:
        uri = f"{target.absolute().as_uri()}?mode={mode}"
        return sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS)
    except (sqlite3.Error, ValueError) as exc:
        if "uri" not in str(exc).lower():
            raise
        # A path SQLite's URI syntax cannot express (a Windows network share). Opened plainly;
        # the readers set `query_only` so that such a connection cannot write either.
        return sqlite3.connect(target, timeout=_BUSY_SECONDS)


def _mark_as_own(conn: sqlite3.Connection, target: Path) -> None:
    """Make a new index file recognisable as this tool's before it is filled.

    The build writes into the file long before it commits. If the mark were part of that one
    transaction, a build that is killed would leave a large file without it, and every later
    `build` and `index` would refuse the file as someone else's. So the mark gets a small
    transaction of its own, first.

    It is decided on the open connection, not from the bytes of the file: reading through
    the connection makes SQLite roll back the journal of a process that was killed, and that
    can take the mark away again (a kill while the mark itself was being committed).
    """
    if conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID:
        return
    if conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
        raise OutputError(
            f"cannot write the search index: {target} is a database this tool did not write; "
            "remove or rename it, or set search.index_file to another name, then run "
            "`avaloqdoc index`"
        )
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")


def describe_index(out: OutputConfig, search: SearchConfig) -> str:
    """One line for `status`: where the index is and what it holds, or what to do about it."""
    target = index_path(out, search)
    if index_state(target)[0] == MISSING:
        return f"{target} (missing: run build or index)"
    try:
        with SearchIndex(out, search) as index:
            index.check()
            return f"{target} ({index.page_count()} pages, tokenizer {index.tokenizer!r})"
    except SearchError as exc:
        return f"{target} (not usable: {exc})"


@dataclass
class IndexStats:
    pages: int = 0  # pages in the index afterwards
    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    rebuilt: bool = False  # the tables were created anew (first build, tokenizer change)
    replaced: bool = False  # an existing index was deleted first (`--rebuild`, or damaged)
    skipped: list[str] = field(default_factory=list)  # files that are not pages

    @property
    def changed(self) -> int:
        return self.added + self.updated + self.removed


def _create_schema(conn: sqlite3.Connection, tokenizer: str) -> None:
    for table in ("pages_fts", "pages", "meta"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
    conn.execute(
        "CREATE TABLE pages (id INTEGER PRIMARY KEY, file TEXT NOT NULL UNIQUE,"
        " url TEXT NOT NULL, digest TEXT NOT NULL)"
    )
    quoted = tokenizer.replace("'", "''")
    conn.execute(
        f"CREATE VIRTUAL TABLE pages_fts USING fts5(title, path, body, tokenize = '{quoted}')"
    )
    conn.execute("INSERT INTO meta(key, value) VALUES ('tokenizer', ?)", (tokenizer,))


def _stored_tokenizer(conn: sqlite3.Connection) -> str | None:
    """The tokenizer of a complete index of the current schema, else None."""
    if conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
        return None
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        return None
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    if not {"meta", "pages", "pages_fts"} <= tables:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = 'tokenizer'").fetchone()
    return row[0] if row else None


class _Unusable(Exception):
    """This tool's own index cannot be used as it is and has to be built anew.

    The text says why, to follow "the search index <file>": "is damaged (...)".
    """


def _is_damage(exc: BaseException) -> bool:
    # A `UnicodeDecodeError` from sqlite3: SQLite's message quotes the schema text of the
    # file, and that text holds bytes that are not UTF-8. Only damage to the schema does that.
    return isinstance(exc, UnicodeDecodeError) or any(sign in str(exc) for sign in _DAMAGE)


def _is_busy(exc: BaseException) -> bool:
    low = str(exc).lower()
    return "locked" in low or "busy" in low


def _other_tokenizer(exc: BaseException) -> str:
    return f"was built with a tokenizer that this Python's SQLite does not have ({exc})"


def _lacks_the_tokenizer_of(target: Path, exc: BaseException) -> bool:
    """True if an SQLite error on the index at `target` comes from a tokenizer that the
    index was built with and this Python's SQLite does not have.

    SQLite 3.45 says "no such tokenizer: x" when such an index is used. SQLite 3.49 (the
    company laptops, 2026-10-02) only says "SQL logic error", so the words are not enough:
    the tokenizer the index names is tried on an FTS5 table in memory.
    """
    if _NO_TOKENIZER in str(exc).lower():
        return True
    if isinstance(exc, UnicodeDecodeError) or _is_busy(exc):
        return False
    # `search` and `status` ask this through their messages, so it must be reading only: the
    # file is opened in the one state in which they open it themselves (in WAL mode SQLite
    # would create files next to it), and never for writing.
    if index_state(target)[0] != OWN:
        return False
    try:
        conn = _connect_existing(target, write=False)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'tokenizer'").fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, UnicodeDecodeError, OSError, ValueError):
        return False
    if not row or not isinstance(row[0], str):
        return False
    quoted = row[0].replace("'", "''")
    probe = sqlite3.connect(":memory:")
    try:
        try:
            probe.execute("CREATE VIRTUAL TABLE known USING fts5(x)")
        except sqlite3.Error:
            return False  # no FTS5 here at all: that is another message, not this one
        try:
            probe.execute(f"CREATE VIRTUAL TABLE probe USING fts5(x, tokenize = '{quoted}')")
        except sqlite3.Error:
            return True
    finally:
        probe.close()
    return False


def build_index(
    out: OutputConfig,
    search: SearchConfig,
    *,
    allow_empty: bool = False,
    rebuild: bool = False,
) -> IndexStats:
    """Bring the search index in step with the page files; returns what changed.

    A page whose indexed text is unchanged is left alone, so a build after a quiet night
    rewrites nothing. A changed tokenizer (or a schema of another version) rebuilds the whole
    index. The update is one transaction: if it fails, the index stays as it was.

    Before the update the index is checked (`_check`). An index of this tool that is
    damaged, or that was built with a tokenizer this SQLite does not have, is deleted and
    built again from the page files, with a warning: the pages are the source, the index is
    only derived from them. `rebuild` asks for the same without a reason. In both cases the
    old index is deleted only once it is known that there are pages to build the new one
    from and that no other process is writing it, and a failure after that leaves an empty
    or unfinished index that the next `index` or `build` completes.

    Without a single page file there is nothing to index. That is an error which leaves the
    index alone and creates nothing (`index` run where the output is not), unless
    `allow_empty`: `build` has just written the pages itself, and an output of no pages gets
    an index of no pages.
    """
    check_index_target(out, search)
    target = index_path(out, search)
    if not allow_empty and not any(isinstance(r, PageRecord) for r in read_pages(out)):
        raise SearchError(_no_pages(out))
    replaced = rebuild and remove_index(out, search)
    try:
        stats = _update(target, out, search, allow_empty)
    except _Unusable as why:
        log.warning("the search index %s %s; building it again from the page files", target, why)
        replaced = remove_index(out, search)
        try:
            stats = _update(target, out, search, allow_empty)
        except _Unusable as again:
            raise SearchError(
                f"the search index {target} {again} and could not be replaced; "
                "delete the file, then run `avaloqdoc index`"
            ) from again
    stats.replaced = bool(replaced)
    return stats


def _no_pages(out: OutputConfig) -> str:
    others = sum(1 for record in read_pages(out) if isinstance(record, str))
    found = f" ({others} files there are not pages this tool wrote)" if others else ""
    return (
        f"no page files under {pages_root(out)}{found}: nothing to index, the search index "
        "is left as it was; run `build` (or fetch the output) first"
    )


def _update(target: Path, out: OutputConfig, search: SearchConfig, allow_empty: bool) -> IndexStats:
    """Open (or create) the index, check it, and make it hold exactly the page files.

    The write lock is taken before the check, not only for the update: `remove_index` of
    another process asks for that lock, and a check that ran without it (about a second on
    the full index) was a window in which `index --rebuild` deleted the file under this
    process. The mark of a new file is committed on its own first (`_mark_as_own`); between
    that commit and the next lock, and before the first lock, a file replaced by another
    process is noticed by its inode and reported instead of being written to.
    """
    stats = IndexStats()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SearchError(_no_access(target, str(exc), writing=True)) from exc
    inode = _inode(target)
    try:
        conn = sqlite3.connect(target, isolation_level=None, timeout=_BUSY_SECONDS)
    except sqlite3.Error as exc:
        raise SearchError(_sqlite_message(target, exc, writing=True)) from exc
    if inode is None:  # SQLite has just created the file: that one is this process's
        inode = _inode(target)
    try:
        _leave_wal_mode(conn, target)
        conn.execute("BEGIN IMMEDIATE")
        try:
            _same_file(target, inode)
            _mark_as_own(conn, target)
            conn.execute("COMMIT")
            conn.execute("BEGIN IMMEDIATE")
            _same_file(target, inode)
            _check(conn)
            _sync(conn, out, search, stats, allow_empty)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:  # SQLite has already rolled back after a full disk
                conn.execute("ROLLBACK")
            raise
        if stats.rebuilt:
            _compact(conn, target)
    except (sqlite3.Error, UnicodeDecodeError) as exc:
        if _is_damage(exc):
            raise _Unusable(f"is damaged ({_damage_text(exc)})") from exc
        # the config's own tokenizer was tried in `require_fts5`
        if _lacks_the_tokenizer_of(target, exc):
            raise _Unusable(_other_tokenizer(exc)) from exc
        # SQLite reports a file that was removed or replaced under the connection as
        # "readonly" (from FTS5 without the DBMOVED detail) or as an I/O error on its journal.
        if _inode(target) != inode and (_is_readonly(exc) or _is_io_error(exc)):
            raise SearchError(_replaced(target)) from exc
        raise SearchError(_sqlite_message(target, exc, writing=True)) from exc
    finally:
        conn.close()
    return stats


def _replaced(target: Path) -> str:
    return (
        f"the search index {target} was removed or replaced by another process while this "
        "one was using it; run the command again"
    )


def _is_readonly(exc: BaseException) -> bool:
    return "readonly" in str(exc).lower()


def _is_io_error(exc: BaseException) -> bool:
    name = getattr(exc, "sqlite_errorname", None) or ""
    return name.startswith("SQLITE_IOERR") or "disk i/o error" in str(exc).lower()


def _inode(target: Path) -> int | None:
    try:
        return target.stat().st_ino
    except OSError:
        return None


def _same_file(target: Path, inode: int | None) -> None:
    """Raise `SearchError` if the file at `target` is not the one this process opened.

    A new file gets its inode when SQLite creates it, so `None` before means any file now.
    """
    now = _inode(target)
    if inode is not None and now != inode:
        raise SearchError(_replaced(target))


def _compact(conn: sqlite3.Connection, target: Path) -> None:
    """Give the space of the dropped tables back after a rebuild in place (0.4 s per 100 MB).

    SQLite keeps freed pages inside the file, so without this a tokenizer change left the
    old index's size inside the new one. An update that only changes pages is not compacted:
    its freed pages are reused by the next update, and `index --rebuild` starts from nothing.
    """
    try:
        if conn.execute("PRAGMA freelist_count").fetchone()[0]:
            conn.execute("VACUUM")
    except sqlite3.Error as exc:  # the index is complete; only its size is not what it could be
        log.warning(
            "the search index %s was built but could not be compacted (%s); `avaloqdoc index "
            "--rebuild` builds it at its full size",
            target,
            exc,
        )


def _leave_wal_mode(conn: sqlite3.Connection, target: Path) -> None:
    """Put an index that another program switched to a write-ahead log back as it was made.

    The mode is kept in the file. In WAL mode every reader creates `-wal` and `-shm` files
    next to the index, so `search` could not be read-only (`index_state`, `OWN_WAL`).
    """
    if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
        return
    try:
        mode = str(conn.execute("PRAGMA journal_mode = DELETE").fetchone()[0]).lower()
    except sqlite3.Error as exc:
        if not _is_busy(exc):
            raise
        mode = "wal"
    if mode == "wal":  # SQLite changes the mode only when no other connection is open
        raise SearchError(
            f"the search index {target} is in WAL mode and cannot be switched back while "
            "another program has it open; close that program, then run `avaloqdoc index`"
        )


def _check(conn: sqlite3.Connection) -> None:
    """Raise `_Unusable` if the content of the index is damaged.

    `quick_check` finds damage to the structure of the file. Whether the full-text data
    still fits the stored text is a question for FTS5 (its `integrity-check` command, which
    writes nothing). SQLite asks it as a part of `quick_check` since version 3.44; an older
    one does not, and there such damage would make searches fail or come back empty while
    `index` found nothing to repair. So it is asked here in any case. Last, the two tables
    must name the same pages: another program that deleted rows from one of them would
    otherwise make the next update fail on a duplicate row id.
    """
    verdict = conn.execute("PRAGMA quick_check(1)").fetchone()
    if verdict is not None and verdict[0] != "ok":
        raise _Unusable(f"is damaged ({_one_line(verdict[0])})")
    if _stored_tokenizer(conn) is None:
        return
    conn.execute("INSERT INTO pages_fts(pages_fts) VALUES ('integrity-check')")
    (orphans,) = conn.execute(
        "SELECT (SELECT count(*) FROM pages_fts WHERE rowid NOT IN (SELECT id FROM pages))"
        " + (SELECT count(*) FROM pages WHERE id NOT IN (SELECT rowid FROM pages_fts))"
    ).fetchone()
    if orphans:
        raise _Unusable(f"is damaged ({orphans} rows stand in one of its tables without the other)")


def _one_line(text: object) -> str:
    """SQLite's verdicts and messages may hold line breaks; a message of this tool is one line."""
    return " ".join(str(text).split())


def _damage_text(exc: BaseException) -> str:
    if isinstance(exc, UnicodeDecodeError):
        return "the text of its schema holds bytes that are not UTF-8"
    return _one_line(exc)


def _sync(
    conn: sqlite3.Connection,
    out: OutputConfig,
    search: SearchConfig,
    stats: IndexStats,
    allow_empty: bool,
) -> None:
    """Inside a transaction: make the tables hold exactly the page files."""
    if _stored_tokenizer(conn) != search.tokenizer:
        _create_schema(conn, search.tokenizer)
        stats.rebuilt = True
    known = {
        file: (row_id, digest)
        for row_id, file, digest in conn.execute("SELECT id, file, digest FROM pages")
    }
    for record in read_pages(out):
        if isinstance(record, str):
            stats.skipped.append(record)
            continue
        stats.pages += 1
        old = known.pop(record.file, None)
        if old is not None and old[1] == record.digest:
            stats.unchanged += 1
            continue
        if old is not None:
            _delete(conn, old[0])
            stats.updated += 1
        else:
            stats.added += 1
        row_id = conn.execute(
            "INSERT INTO pages(file, url, digest) VALUES (?, ?, ?)",
            (record.file, record.url, record.digest),
        ).lastrowid
        conn.execute(
            "INSERT INTO pages_fts(rowid, title, path, body) VALUES (?, ?, ?, ?)",
            (row_id, record.title, record.path, record.body),
        )
    if stats.pages == 0 and not allow_empty:
        raise SearchError(_no_pages(out))
    for row_id, _ in known.values():
        _delete(conn, row_id)
        stats.removed += 1
    if stats.changed or stats.rebuilt:
        conn.execute("INSERT INTO pages_fts(pages_fts) VALUES ('optimize')")


def _delete(conn: sqlite3.Connection, row_id: int) -> None:
    conn.execute("DELETE FROM pages_fts WHERE rowid = ?", (row_id,))
    conn.execute("DELETE FROM pages WHERE id = ?", (row_id,))


def _sqlite_message(target: Path, exc: BaseException, *, writing: bool = False) -> str:
    """What an SQLite error means for the user of the index, and what to do about it."""
    text = _one_line(exc)
    low = text.lower()
    if getattr(exc, "sqlite_errorname", None) == "SQLITE_READONLY_DBMOVED":
        return _replaced(target)
    if "no such module" in low:
        return (
            "this Python's SQLite has no FTS5 full-text module, so the search index cannot be "
            "built or read; use a Python whose sqlite3 includes FTS5 (the python.org builds do)"
        )
    if _is_busy(exc):
        return (
            f"the search index {target} is in use by another avaloqdoc process (a build or a "
            "search); try again in a minute"
        )
    if _lacks_the_tokenizer_of(target, exc):
        return (
            f"the search index {target} {_other_tokenizer(exc)}; run `avaloqdoc index`, "
            "which builds it again with the tokenizer of the config"
        )
    if "full" in low:
        return f"cannot write the search index {target}: {text}; the index is as it was before"
    if _is_io_error(exc):
        verb = "writing" if writing else "reading"
        return (
            f"the file system reported an error {verb} the search index {target} or the "
            f"files next to it ({text}); check the disk and the directory, then run the "
            "command again"
        )
    if any(sign in low for sign in _NO_ACCESS):
        return _no_access(target, text, writing=writing)
    if _is_damage(exc):
        return (
            f"the search index {target} is damaged ({_damage_text(exc)}); run `avaloqdoc "
            "index`, which builds it again from the page files"
        )
    return (
        f"search index {target}: {text}; if this persists, run `avaloqdoc index --rebuild` "
        "to build the index again from the page files"
    )


# --------------------------------------------------------------------------- queries

# Words that say nothing about the subject of a question. They are left out of the query
# (unless nothing else is left); the index itself keeps every word.
STOPWORDS = frozenset(
    """
    a about all also am an and any are as at be been being but by can can't cannot could did
    do does doing done for from get had has have having how i if in into is it its just like
    make me my need of on or our should so some than that the their them then there these
    they this those to up use used using want was we were what when where which while who
    why will with within without would you your
    """.split()
)

_UNUSABLE = re.compile("[\x00\ud800-\udfff]")
_WORD_EDGE = re.compile(r"^\W+|\W+$")
_TOKEN = re.compile(r"[^\W_]+")


def query_words(query: str) -> list[str]:
    """The words of a question that are searched for, each as typed, without repeats.

    A word is what stands between blanks, less the punctuation around it, so an identifier
    stays whole (`avq.aml_prn`, `it.log_begin`, `doc$order`). Stop words are dropped unless
    the question consists of nothing else.
    """
    words: list[str] = []
    seen: set[str] = set()
    # A NUL ends a string for SQLite, and a byte of the command line that is not UTF-8
    # arrives as a lone surrogate, which cannot be passed on at all: both separate words.
    for raw in _UNUSABLE.sub(" ", query).split():
        word = _WORD_EDGE.sub("", raw)
        key = word.lower()
        if not _TOKEN.search(word) or key in seen:
            continue
        seen.add(key)
        words.append(word)
    kept = [w for w in words if w.lower() not in STOPWORDS]
    return kept or words


def match_expression(query: str) -> str | None:
    """The FTS5 query for a question: any of its words may match, None if it has no word.

    Each word is passed as a quoted string, which FTS5 splits with the index's own
    tokenizer: `"avq.aml_prn"` becomes the phrase avq, aml, prn in that order, so an
    identifier matches where its parts stand together. Nothing the user types is read as
    FTS5 syntax.
    """
    words = query_words(query)
    if not words:
        return None
    return " OR ".join('"' + word.replace('"', '""') + '"' for word in words)


@dataclass(frozen=True)
class Hit:
    rank: int  # 1 = best
    file: str  # page file below output/, forward slashes
    title: str
    path: str  # breadcrumb, levels joined with " > "
    url: str  # the page on docs.avaloq.com
    snippet: str  # excerpt of the body with the matching words in [brackets]
    score: float  # BM25, lower is better

    def as_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "title": self.title,
            "path": self.path,
            "file": self.file,
            "url": self.url,
            "snippet": self.snippet,
            "score": round(self.score, 6),
        }


@dataclass(frozen=True)
class SearchResult:
    query: str
    sections: list[str]  # the section filter as applied (normalised), empty = everywhere
    total: int  # pages that match, before the limit
    hits: list[Hit]


class SearchIndex:
    """A search index opened for reading."""

    def __init__(self, out: OutputConfig, search: SearchConfig) -> None:
        self.cfg = search
        self.path = index_path(out, search)
        state, reason = index_state(self.path)
        if state == MISSING:
            raise SearchError(
                f"no search index at {self.path}; run `avaloqdoc build` on the machine that "
                "crawls, or `avaloqdoc index` where only the output is present"
            )
        if state == UNREADABLE:
            raise SearchError(_no_access(self.path, reason, writing=False))
        if state == EMPTY:
            raise SearchError(
                f"the search index {self.path} is empty: an index build did not finish; run "
                "`avaloqdoc index` to build it"
            )
        if state == NOT_A_FILE:
            raise SearchError(
                f"cannot read the search index: {self.path} is a symbolic link or not a file; "
                "remove or rename it, then run `avaloqdoc index`"
            )
        if state == OWN_WAL:
            raise SearchError(
                f"the search index {self.path} was switched to WAL mode by another program. "
                "It is not read like that, because SQLite would create files next to it; "
                "run `avaloqdoc index`, which switches it back"
            )
        if state != OWN:
            raise SearchError(
                f"{self.path} is not a search index this tool wrote. Move that file away, or "
                "set search.index_file to another name; then run `avaloqdoc index`"
            )
        blocked = sidecar_problem(self.path, writing=False)
        if blocked:
            raise SearchError(blocked)
        recovered = False
        try:
            self._open(write=False)
        except (sqlite3.Error, UnicodeDecodeError) as exc:
            # "attempt to write a readonly database" on a read-only connection: a build that
            # was killed left its journal behind. Opened for writing, SQLite undoes the
            # unfinished changes and the index is as the last complete build left it.
            if "readonly" not in str(exc).lower():
                raise SearchError(_sqlite_message(self.path, exc)) from exc
            try:
                self._open(write=True)
            except (sqlite3.Error, UnicodeDecodeError) as again:
                if _is_damage(again) or _is_busy(again):
                    raise SearchError(_sqlite_message(self.path, again)) from again
                # the journal is undone by now; what failed is the index's own tokenizer
                if _lacks_the_tokenizer_of(self.path, again):
                    raise SearchError(_sqlite_message(self.path, again)) from again
                raise SearchError(
                    f"the search index {self.path} was left unfinished by an interrupted "
                    f"build, and this user may not repair it ({again}); run `avaloqdoc index` "
                    "as a user who may write the file, its journal and their directory"
                ) from again
            recovered = True
        if self.tokenizer is None:
            self._conn.close()
            if recovered:
                raise SearchError(
                    f"the search index {self.path} was left unfinished by an interrupted "
                    "build, and there is no earlier complete index to go back to; run "
                    "`avaloqdoc index` to build it"
                )
            raise SearchError(
                f"the search index {self.path} is incomplete or from another version of this "
                "tool. If a build or an `index` is running right now, wait for it to finish; "
                "otherwise run `avaloqdoc index` to build it"
            )
        if recovered:
            log.warning(
                "a journal lay next to the search index (an interrupted build, or a stray file "
                "of that name) and was rolled back; the index is back at its last complete "
                "state. Run `avaloqdoc index` to bring it up to date"
            )
        if self.tokenizer != search.tokenizer:
            log.warning(
                "the search index was built with tokenizer %r but search.tokenizer is now %r; "
                "searching with the index as built. Run `avaloqdoc index` to apply the change",
                self.tokenizer,
                search.tokenizer,
            )

    def _connect(self, write: bool) -> sqlite3.Connection:
        return _connect_existing(self.path, write=write)

    def _open(self, write: bool) -> None:
        self._conn = self._connect(write)
        try:
            self.tokenizer = _stored_tokenizer(self._conn)
            if self.tokenizer is not None:  # fails here if this SQLite has no FTS5
                self._conn.execute("SELECT 1 FROM pages_fts WHERE pages_fts MATCH 'a' LIMIT 1")
            self._conn.execute("PRAGMA query_only = ON")
        except (sqlite3.Error, UnicodeDecodeError):
            self._conn.close()
            raise

    def __enter__(self) -> SearchIndex:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    def _rows(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
        """The rows of a query; a damaged or locked index is a `SearchError`, not a traceback."""
        try:
            return self._conn.execute(sql, parameters).fetchall()
        except (sqlite3.Error, UnicodeDecodeError) as exc:
            raise SearchError(_sqlite_message(self.path, exc)) from exc
        except UnicodeError as exc:  # a lone surrogate in a value, from bytes that are not UTF-8
            raise SearchError(f"not valid text, cannot be looked up: {parameters!r}") from exc

    def check(self) -> None:
        """Raise `SearchError` if the content of the index is damaged (about 0.6 s per 100 MB).

        `quick_check` only: FTS5's own check needs a connection that may write (`_check`).
        """
        verdict = self._rows("PRAGMA quick_check(1)")
        if verdict and verdict[0][0] != "ok":
            raise SearchError(
                f"the search index {self.path} is damaged ({_one_line(verdict[0][0])}); run "
                "`avaloqdoc index`, which builds it again from the page files"
            )

    def page_count(self) -> int:
        return int(self._rows("SELECT count(*) FROM pages")[0][0])

    def has_page(self, file: str) -> bool:
        return bool(self._rows("SELECT 1 FROM pages WHERE file = ?", (file,)))

    def top_sections(self) -> list[str]:
        """The first breadcrumb level of every page, sorted: shown when a section is unknown."""
        rows = self._rows("SELECT DISTINCT path FROM pages_fts WHERE path != ''")
        return sorted({path.split(PATH_JOIN)[0] for (path,) in rows}, key=str.lower)

    def search(
        self, query: str, sections: Iterable[str] = (), limit: int | None = None
    ) -> SearchResult:
        """The best `limit` pages for `query`, optionally only under the given sections.

        A section is matched like `crawl --section`: a plain name is any breadcrumb level (or
        the page title), a name with ` > ` is consecutive levels. Letter case is ignored.
        Raises `SearchError` for a query without a word and for a section no page is under.
        """
        limit = self.cfg.limit if limit is None else limit
        if limit < 1:
            raise SearchError("the limit must be 1 or more")
        query = " ".join(_UNUSABLE.sub(" ", query).split())
        try:
            wanted = normalize_sections(list(sections))
        except FlareError as exc:
            raise SearchError(str(exc)) from exc
        expression = match_expression(query)
        if expression is None:
            raise SearchError("the query has no word to search for")
        weights = (self.cfg.weight_title, self.cfg.weight_path, self.cfg.weight_body)
        try:
            rows = self._conn.execute(
                "SELECT pages.id, pages.file, pages.url, pages_fts.title, pages_fts.path,"
                " bm25(pages_fts, ?, ?, ?) AS score"
                " FROM pages_fts JOIN pages ON pages.id = pages_fts.rowid"
                " WHERE pages_fts MATCH ? ORDER BY score, pages.file",
                (*weights, expression),
            ).fetchall()
            if wanted:
                under = _SectionFilter(wanted)
                rows = [row for row in rows if under(row[4], row[3])]
                if not rows and not self._any_under(wanted):  # a typo, not a section
                    raise SearchError(
                        f"no page is under the section {', '.join(repr(s) for s in wanted)}. "
                        "A section is a name from a page's breadcrumb path. The top-level "
                        "sections are: " + "; ".join(self.top_sections())
                    )
            best = rows[:limit]
            snippets = self._snippets(expression, [row[0] for row in best])
        except (sqlite3.Error, UnicodeDecodeError) as exc:
            raise SearchError(_sqlite_message(self.path, exc)) from exc
        hits = [
            Hit(rank, file, title, path, url, snippets.get(row_id, ""), score)
            for rank, (row_id, file, url, title, path, score) in enumerate(best, start=1)
        ]
        return SearchResult(query, wanted, len(rows), hits)

    def _any_under(self, wanted: list[str]) -> bool:
        under = _SectionFilter(wanted)
        rows = self._conn.execute("SELECT path, title FROM pages_fts")
        return any(under(path, title) for path, title in rows)

    def _snippets(self, expression: str, row_ids: list[int]) -> dict[int, str]:
        found: dict[int, str] = {}
        for first in range(0, len(row_ids), 500):  # SQLite limits the variables of a statement
            some = row_ids[first : first + 500]
            marks = ",".join("?" * len(some))
            rows = self._conn.execute(
                "SELECT rowid, snippet(pages_fts, 2, '[', ']', ' ... ', ?) FROM pages_fts"
                f" WHERE pages_fts MATCH ? AND rowid IN ({marks})",
                (self.cfg.snippet_tokens, expression, *some),
            )
            found.update((row_id, " ".join((text or "").split())) for row_id, text in rows)
        return found


class _SectionFilter:
    """`crawl --section` matching applied to the breadcrumb path stored with a page."""

    def __init__(self, wanted: list[str]) -> None:
        self.wanted = wanted
        self._seen: dict[tuple[str, str], bool] = {}

    def __call__(self, path: str, title: str) -> bool:
        key = (path, title)
        if key not in self._seen:
            levels = path.split(PATH_JOIN) if path else []
            entry = TocEntry(url="", title=title, path=levels)
            self._seen[key] = matches_sections(entry, self.wanted)
        return self._seen[key]


def format_result(result: SearchResult, output_dir: Path) -> str:
    """The results as text for a person or a model to pick a page from."""
    asked = f'"{result.query}"'
    scope = f" under section {', '.join(result.sections)}" if result.sections else ""
    if not result.hits:
        lines = [
            f"No page{scope} matches {asked}.",
            "Search again with other words for the same thing, or with fewer words. "
            "An identifier must be spelled as in the code.",
        ]
        if result.sections:
            lines.append("Or search again without --section.")
        return "\n".join(lines)
    count = f"{len(result.hits)} page{'s' if len(result.hits) != 1 else ''}"
    lines = [
        f"{count}{scope} for {asked}, best first. "
        "Text is an excerpt of the page; words that match are in [brackets]. "
        "To read a page, open its File.",
    ]
    for hit in result.hits:
        lines += [
            "",
            f"{hit.rank}. {hit.title}",
            f"   Path: {hit.path or '(top level)'}",
            f"   File: {output_dir / hit.file}",
            f"   Text: {hit.snippet}",
        ]
    if result.total > len(result.hits):  # there are more matches than shown
        lines += [
            "",
            "If none of these is the page you need, search again with more specific words, "
            'or narrow it to one part of the documentation with --section "<a name from a '
            'Path above>".',
        ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- evaluation


@dataclass(frozen=True)
class GoldenQuery:
    id: str
    type: str  # one of QUERY_TYPES
    query: str
    expect: tuple[str, ...]  # page files; finding any one of them is a hit
    sections: tuple[str, ...] = ()
    gap: str = ""  # one of QUERY_GAPS or empty: how far the wording is from the page's


def load_golden(path: Path) -> list[GoldenQuery]:
    """Read a golden query file: a YAML list of queries, see `docs/operations.md`, section 4.3.

    A key the file format does not know is an error: a misspelled `section` would otherwise
    be ignored and change the result without a word.
    """
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except OSError as exc:
        raise SearchError(f"cannot read the golden query file {path}: {exc}") from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise SearchError(f"the golden query file {path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise SearchError(f"the golden query file {path} must be a list of queries")
    queries: list[GoldenQuery] = []
    ids: set[str] = set()
    for number, item in enumerate(raw, start=1):
        where = f"{path}, query {number}"
        if not isinstance(item, dict):
            raise SearchError(f"{where}: must be a mapping with id, type, query and expect")
        unknown = sorted(str(key) for key in set(item) - _GOLDEN_KEYS)
        if unknown:
            raise SearchError(
                f"{where}: unknown key {', '.join(unknown)}; the keys are "
                + ", ".join(sorted(_GOLDEN_KEYS))
            )
        ident, kind, text = item.get("id"), item.get("type"), item.get("query")
        if not isinstance(ident, str) or not ident.strip():
            raise SearchError(f"{where}: `id` must be a non-empty text")
        where = f"{path}, query {number} ({ident})"
        if ident in ids:
            raise SearchError(f"{where}: the id is used twice")
        ids.add(ident)
        if kind not in QUERY_TYPES:
            raise SearchError(f"{where}: `type` must be one of {', '.join(QUERY_TYPES)}")
        if not isinstance(text, str) or match_expression(text) is None:
            raise SearchError(f"{where}: `query` must be a text with at least one word")
        for key, value in item.items():
            if any(_UNUSABLE.search(t) for t in _texts_in(value)):
                raise SearchError(f"{where}: `{key}` holds a character that is not valid text")
        expect = item.get("expect")
        if isinstance(expect, str):
            expect = [expect]
        if (
            not isinstance(expect, list)
            or not expect
            or not all(isinstance(e, str) and e.strip() for e in expect)
        ):
            raise SearchError(f"{where}: `expect` must list at least one page file")
        section = item.get("section")
        if section in (None, ""):
            section = []
        elif isinstance(section, str):
            section = [section]
        if not isinstance(section, list) or not all(isinstance(s, str) for s in section):
            raise SearchError(f"{where}: `section` must be a section name or a list of them")
        try:
            normalize_sections(section)  # the same rule as `search --section`, found now
        except FlareError as exc:
            raise SearchError(f"{where}: `section`: {exc}") from exc
        gap = item.get("gap")
        if gap is None:
            gap = ""
        if gap not in ("", *QUERY_GAPS):
            raise SearchError(f"{where}: `gap` must be one of {', '.join(QUERY_GAPS)}")
        if not isinstance(item.get("notes", ""), str):
            raise SearchError(f"{where}: `notes` must be a text")
        queries.append(
            GoldenQuery(ident, kind, text, tuple(e.strip() for e in expect), tuple(section), gap)
        )
    return queries


class _StrictLoader(yaml.SafeLoader):
    """`safe_load` keeps the last of two equal keys without a word; a golden query with two
    `expect:` lines would silently test only one of them."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen = set()
        for key_node, _ in node.value:  # the keys written here, before `<<:` merges others in
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                twice = key in seen
            except TypeError as exc:  # a list or a mapping as a key
                raise yaml.constructor.ConstructorError(
                    None, None, f"the key {key!r} cannot be a key", key_node.start_mark
                ) from exc
            if twice:
                raise yaml.constructor.ConstructorError(
                    None, None, f"the key {key!r} is given twice", key_node.start_mark
                )
            seen.add(key)
        self.flatten_mapping(node)  # `<<:` merge keys, as `safe_load` resolves them
        return super().construct_mapping(node, deep)


def _texts_in(value: object) -> Iterator[str]:
    """Every string inside a YAML value, however deep."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, inner in value.items():
            yield from _texts_in(key)
            yield from _texts_in(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _texts_in(inner)


@dataclass(frozen=True)
class EvalRow:
    query: GoldenQuery
    rank: int | None  # position of the first expected page, None if not within EVAL_DEPTH
    judged: bool  # False if none of the expected pages is in this index
    first: str  # the page that came first (empty if nothing matched)


def evaluate(index: SearchIndex, queries: list[GoldenQuery]) -> list[EvalRow]:
    rows = []
    for query in queries:
        if not any(index.has_page(file) for file in query.expect):
            rows.append(EvalRow(query, None, False, ""))
            continue
        try:
            result = index.search(query.query, query.sections, limit=EVAL_DEPTH)
        except SearchError as exc:
            raise SearchError(f"golden query {query.id}: {exc}") from exc
        rank = next((hit.rank for hit in result.hits if hit.file in query.expect), None)
        rows.append(EvalRow(query, rank, True, result.hits[0].file if result.hits else ""))
    return rows


def hit_rates(rows: list[EvalRow]) -> dict[str, tuple[int, float, float]]:
    """Per query type and for "all": (queries judged, top-1 rate, top-5 rate), rates 0..1.

    A type without a judged query is left out.
    """
    rates: dict[str, tuple[int, float, float]] = {}
    for kind in (*QUERY_TYPES, "all"):
        judged = [r for r in rows if r.judged and kind in (r.query.type, "all")]
        if not judged:
            continue
        top1 = sum(1 for r in judged if r.rank == 1)
        top5 = sum(1 for r in judged if r.rank is not None and r.rank <= 5)
        rates[kind] = (len(judged), top1 / len(judged), top5 / len(judged))
    return rates


def eval_report(rows: list[EvalRow], pages: int) -> str:
    """The evaluation as text: one line per query, then the hit rates per query type."""
    lines = [
        f"Golden queries against an index of {pages} pages. Rank = position of the first "
        f"expected page in the results (looked at the first {EVAL_DEPTH}).",
        "",
        f"{'rank':<9} {'type':<10} {'gap':<7} id",
    ]
    for row in rows:
        if not row.judged:
            rank = "no page"
        elif row.rank is None:
            rank = "miss"
        else:
            rank = str(row.rank)
        lines.append(f"{rank:<9} {row.query.type:<10} {row.query.gap or '-':<7} {row.query.id}")
        if row.judged and row.rank != 1:
            lines.append(f"{'':<28} came first: {row.first or '(no result at all)'}")
    lines += ["", f"{'type':<12}{'queries':>8}{'top-1':>9}{'top-5':>9}"]
    for kind, (count, top1, top5) in hit_rates(rows).items():
        lines.append(f"{kind:<12}{count:>8}{top1:>9.1%}{top5:>9.1%}")
    unjudged = [row.query.id for row in rows if not row.judged]
    if unjudged:
        lines += [
            "",
            f"Not counted: {len(unjudged)} queries whose expected pages are not in this index "
            f'("no page" above). Either the output does not cover their section, or the '
            "documentation moved the page and the golden file needs the new file name.",
        ]
    return "\n".join(lines)
