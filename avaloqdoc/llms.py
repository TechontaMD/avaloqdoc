"""Write llms.txt (index), per-page Markdown files, and optional llms-full.txt.

Format follows https://llmstxt.org/: H1 name, blockquote summary, free text,
then H2 sections whose items are `- [title](url): notes`.

One `llms.txt` holds at most `output.index_max_entries` entries. A larger index is split
along the breadcrumb hierarchy: the file then lists one `<section>/llms.txt` per child
section (plus the pages that sit directly at its level), and each child is split again if
it is still too large. A small output is therefore a single file, as it always was.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from avaloqdoc.config import OutputConfig
from avaloqdoc.extract import Document

log = logging.getLogger(__name__)

_SLUG_BAD = re.compile(r"[^a-z0-9/_-]+")
_MAX_SEGMENT = 120  # leaves room for the page extension well under the 255-byte file-name limit


def _cap(segment: str) -> str:
    """Shorten an over-long path segment, keeping it unique via a hash of the original."""
    if len(segment) <= _MAX_SEGMENT:
        return segment
    digest = hashlib.sha1(segment.encode()).hexdigest()[:8]
    return f"{segment[: _MAX_SEGMENT - 9].rstrip('-')}-{digest}"


def slug_for(url: str) -> str:
    """Filesystem-safe path (may contain '/') derived from the URL path."""
    parts = urlsplit(url)
    path = parts.path.strip("/") or "index"
    path = re.sub(r"\.(x?html?|php|aspx?)$", "", path, flags=re.I)
    path = path.lower()
    path = _SLUG_BAD.sub("-", path).strip("-/")
    path = re.sub(r"-{2,}", "-", path)
    path = re.sub(r"/index$", "", path) or "index"
    path = "/".join(_cap(seg) for seg in path.split("/"))
    if parts.query:
        path += "-" + hashlib.sha1(parts.query.encode()).hexdigest()[:8]
    return path


def _crumbs(doc: Document, skip: tuple[str, ...]) -> list[str]:
    """Breadcrumb levels that count for grouping: no skipped names, no unresolved `?` nodes."""
    skip_l = {s.lower() for s in skip}
    return [c for c in doc.breadcrumbs if c.lower() not in skip_l and c != "?"]


def _path_section(doc: Document) -> str:
    first = urlsplit(doc.url).path.strip("/").split("/")[0]
    first = re.sub(r"\.(x?html?)$", "", first, flags=re.I)
    return first.replace("-", " ").replace("_", " ").title() if first else "Pages"


def section_for(doc: Document, skip: tuple[str, ...] = ("Home",), depth: int = 1) -> str:
    """Group key for the index: first `depth` breadcrumb levels, else URL path root."""
    crumbs = _crumbs(doc, skip)
    return " / ".join(crumbs[:depth]) if crumbs else _path_section(doc)


def _link(slug: str, out: OutputConfig, up: int = 0) -> str:
    """Link to a page file; `up` is how many directories the linking index sits below output/."""
    rel = "/".join(part for part in (out.pages_dir, f"{slug}{out.page_ext}") if part)
    return f"{out.link_base.rstrip('/')}/{rel}" if out.link_base else "../" * up + rel


def render_page(doc: Document, fetched_at: str) -> str:
    head = [f"# {doc.title}", "", f"Source: {doc.url}", f"Fetched: {fetched_at}"]
    if doc.breadcrumbs:
        head.append("Path: " + " > ".join(doc.breadcrumbs))
    return "\n".join(head) + "\n\n" + doc.markdown


INDEX_NAME = "llms.txt"
# An index with more entries than this tells its reader to search it instead of reading it
# through. Measured 2026-09-30 with Claude Code's file-read tool: one call returns about 200 to
# 240 entries (25,000 tokens at 90 to 105 tokens per entry) and then stops.
SEARCH_HINT_ENTRIES = 200
Entry = tuple[Document, str]  # (document, page slug)


@dataclass
class _Node:
    """One breadcrumb level: the pages that end here and the levels below."""

    name: str = ""
    pages: list[tuple[int, Entry]] = field(default_factory=list)  # (input position, entry)
    children: dict[str, _Node] = field(default_factory=dict)
    total: int = 0  # pages here and below

    def own_pages(self) -> list[Entry]:
        return [entry for _, entry in self.pages]

    def all_pages(self) -> list[Entry]:
        """Every page at and below this level, in the order the caller supplied them.

        The order matters: pages with the same title are listed in input order, as the
        single-file index always did.
        """
        found: list[tuple[int, Entry]] = []

        def collect(node: _Node) -> None:
            found.extend(node.pages)
            for child in node.children.values():
                collect(child)

        collect(self)
        return [entry for _, entry in sorted(found, key=lambda item: item[0])]


@dataclass
class IndexFile:
    """One `llms.txt` to write: where it goes and what it lists."""

    dirs: tuple[str, ...]  # directories below output/; () is the top-level index
    path: tuple[str, ...]  # breadcrumb names from the top; () is the top-level index
    pages: list[Entry]
    children: list[tuple[str, str, int]] = field(default_factory=list)  # (name, dir, pages)
    total: int = 0  # pages at and below this level

    @property
    def entries(self) -> int:
        return len(self.pages) + len(self.children)

    @property
    def rel_path(self) -> str:
        return "/".join([*self.dirs, INDEX_NAME])


# Names Windows refuses for a file or directory, whatever the extension.
_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def _dir_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return _cap(slug) or "section"


def _reserved_dirs(out: OutputConfig, top_level: bool) -> set[str]:
    """Directory names a section must not take at this level."""
    reserved = set(_WINDOWS_RESERVED)
    if top_level:
        # The pages directory sits next to the top-level sections. Compare in lower case:
        # section directories are lower-case, and macOS and Windows ignore case.
        first = next((part for part in Path(out.pages_dir).parts if part != "."), "")
        if first:
            reserved.add(first.lower())
    return reserved


def _child_dirs(node: _Node, reserved: set[str]) -> dict[str, str]:
    """A distinct directory name per child section.

    The result depends only on the set of names, not on their order in the input.
    """
    taken = set(reserved)
    dirs: dict[str, str] = {}
    for name in sorted(node.children, key=lambda n: (n.lower(), n)):
        base = slug = _dir_slug(name)
        attempt = 0
        while slug in taken:  # a sibling, a reserved name, or an earlier suffixed name
            salt = name if attempt == 0 else f"{name}\0{attempt}"
            slug = _cap(f"{base}-{hashlib.sha1(salt.encode()).hexdigest()[:6]}")
            attempt += 1
        taken.add(slug)
        dirs[name] = slug
    return dirs


def plan_indexes(entries: list[Entry], out: OutputConfig) -> list[IndexFile]:
    """Decide which index files to write so that none exceeds `out.index_max_entries`.

    A level that fits is written as one file listing every page below it. A level that does
    not fit lists its child sections instead, and each child is planned the same way. A level
    with no child sections cannot be split and is written whole (the caller warns).
    """
    skip = tuple(out.skip_crumbs)
    root = _Node()
    for position, (doc, slug) in enumerate(entries):
        node = root
        node.total += 1
        for crumb in _crumbs(doc, skip):
            node = node.children.setdefault(crumb, _Node(name=crumb))
            node.total += 1
        node.pages.append((position, (doc, slug)))

    cap = out.index_max_entries
    files: list[IndexFile] = []

    def walk(node: _Node, dirs: tuple[str, ...], path: tuple[str, ...]) -> None:
        if cap <= 0 or node.total <= cap or not node.children:
            files.append(IndexFile(dirs, path, node.all_pages(), total=node.total))
            return
        child_dirs = _child_dirs(node, _reserved_dirs(out, top_level=not dirs))
        listed = [(name, child_dirs[name], node.children[name].total) for name in child_dirs]
        files.append(IndexFile(dirs, path, node.own_pages(), listed, node.total))
        for name, slug, _ in listed:
            walk(node.children[name], (*dirs, slug), (*path, name))

    walk(root, (), ())
    return files


def _index_link(out: OutputConfig, dirs: tuple[str, ...], origin: tuple[str, ...]) -> str:
    """Link to the index in `dirs` from the index in `origin` (both below output/)."""
    if out.link_base:
        return f"{out.link_base.rstrip('/')}/{'/'.join([*dirs, INDEX_NAME])}"
    shared = 0
    while shared < min(len(dirs), len(origin)) and dirs[shared] == origin[shared]:
        shared += 1
    return "../" * (len(origin) - shared) + "/".join([*dirs[shared:], INDEX_NAME])


def _page_groups(index: IndexFile, out: OutputConfig) -> list[tuple[str, list[Entry]]]:
    """Pages of one index under their `## ` headings: the breadcrumb levels below this index."""
    skip = tuple(out.skip_crumbs)
    depth = len(index.path)
    groups: dict[str, list[Entry]] = defaultdict(list)
    for doc, slug in index.pages:
        below = _crumbs(doc, skip)[depth:]
        if below:
            key = " / ".join(below[: out.section_depth])
        else:  # the page sits at this level itself
            key = index.path[-1] if index.path else _path_section(doc)
        groups[key].append((doc, slug))
    own = index.path[-1] if index.path else None  # a section's own pages come first
    ordered = sorted(groups, key=lambda k: (k != own, k.lower()))
    return [(k, sorted(groups[k], key=lambda t: t[0].title.lower())) for k in ordered]


def render_index_file(
    index: IndexFile,
    files: int,
    name: str,
    description: str,
    out: OutputConfig,
    when: str,
    within_cap: bool = True,
) -> str:
    """Text of one index. `files` is how many index files the whole output has;
    `within_cap` is False if any of them holds more entries than the cap."""
    up = len(index.dirs)
    if index.path:
        where = " > ".join(index.path)
        parent = _index_link(out, index.dirs[:-1], index.dirs)
        lines = [f"# {name}: {where}", ""]
        intro = (
            f"Generated {when}. Index of the {index.total} pages under {where}. "
            f"It is part of a larger index: [one level up]({parent})."
        )
    else:
        lines = [f"# {name}", ""]
        if description:
            lines += [f"> {description}", ""]
        intro = f"Generated {when} from {index.total} pages."
    if index.children:
        if not index.path:
            limit = f" of at most {out.index_max_entries} entries each" if within_cap else ""
            intro += f" The pages are listed in {files} index files{limit}."
        intro += (
            " This file does not list every page: open the index of the section that matches"
            " your topic under Sections below. It lists the pages of that section, or further"
            " section indexes if the section is large. If you cannot tell which section holds"
            " your topic, do not guess: search every index below this one for a word from your"
            f" question. They are the files named {INDEX_NAME} in this directory and in its"
            " sub-directories."
        )
    else:
        intro += (
            " Each link is a Markdown rendering of one documentation page; the original URL"
            " is recorded at the top of every page."
        )
    lines += [intro, ""]
    if index.entries > SEARCH_HINT_ENTRIES:
        lines += [
            f"This file is long: {index.entries} entries. Do not read it from top to bottom;"
            " a tool that reads a file in one call may stop before the end. Search it for a"
            " word from your question instead. Each entry is one line: the page title, the"
            " path of the page file, and a one-sentence summary.",
            "",
        ]

    if index.children:
        lines += ["## Sections", ""]
        for child, slug, pages in index.children:
            link = _index_link(out, (*index.dirs, slug), index.dirs)
            lines.append(f"- [{child}]({link}): index of {pages} pages")
        lines.append("")
    for heading, group in _page_groups(index, out):
        lines += [f"## {heading}", ""]
        for doc, slug in group:
            note = f": {doc.summary}" if doc.summary else ""
            lines.append(f"- [{doc.title}]({_link(slug, out, up)}){note}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_index(
    name: str, description: str, entries: list[Entry], out: OutputConfig, when: str
) -> str:
    """The whole output as a single index, whatever its size."""
    index = IndexFile((), (), list(entries), total=len(entries))
    return render_index_file(index, 1, name, description, out, when)


class OutputError(RuntimeError):
    """The output directory is in a state the writer must not write into."""


# What every index this module writes starts with; see `render_index_file`.
_GENERATED = re.compile(
    r"^Generated .*?(?: from \d+ pages\.|\. Index of the \d+ pages under )", re.M
)


def _is_generated_index(path: Path) -> bool:
    """True if `path` reads like an index this tool wrote (a heading, then "Generated ...")."""
    try:
        with path.open("rb") as fh:
            head = fh.read(65536).decode("utf-8", errors="replace")
    except OSError:
        return False
    return head.startswith("# ") and _GENERATED.search(head) is not None


def _file_id(path: Path) -> tuple[int, int] | None:
    """What a path is on disk, whatever its spelling: (device, inode), or None if missing.

    Paths are compared by this, not as strings: on a file system that ignores letter case
    (macOS, Windows) `output/S0/llms.txt` and `output/s0/llms.txt` are one file.
    """
    try:
        st = path.lstat()
    except OSError:
        return None
    return st.st_dev, st.st_ino


def index_files(out: OutputConfig) -> list[Path]:
    """The index files of this output: the top-level one and the section indexes.

    Only regular files named `llms.txt` that this tool wrote. A directory of that name, a
    symbolic link, and a file someone else put there are none of its business: they are
    neither removed as stale by `build` nor deleted by `clean`. The top-level file is always
    an index (`build` overwrites it and `clean` has always removed it).
    """
    top = out.output_dir / INDEX_NAME
    found = []
    for path in out.output_dir.rglob(INDEX_NAME):
        if path.is_symlink() or not path.is_file():
            continue
        if path == top or _is_generated_index(path):
            found.append(path)
    return sorted(found)


def check_index_targets(files: list[IndexFile], out: OutputConfig) -> None:
    """Refuse to write an index through a symbolic link or over something that is not a file.

    `output/llms.txt` and every `output/<section>/llms.txt` must be a regular file or not
    exist yet, and `output/<section>/` a real directory: a link there would send the index
    outside the output directory and overwrite whatever it points at.
    """
    for index in files:
        where = repr(" > ".join(index.path)) if index.path else "the whole output"
        current = out.output_dir
        for part in index.dirs:
            current = current / part
            if current.is_symlink() or (current.exists() and not current.is_dir()):
                raise OutputError(
                    f"cannot write the index of {where}: {current} is a symbolic "
                    "link or a file, not a directory of this output; remove or rename it"
                )
        target = current / INDEX_NAME
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise OutputError(
                f"cannot write the index of {where}: {target} is a symbolic link "
                "or a directory; remove or rename it"
            )


def prune_empty_dirs(start: Path, stop: Path) -> None:
    """Remove `start` and its parents while they are empty, never `stop` or anything above."""
    stop = stop.resolve()
    current = start
    while current.resolve() != stop and stop in current.resolve().parents:
        if not current.is_dir() or any(current.iterdir()):
            return
        current.rmdir()
        current = current.parent


def _write_indexes(
    files: list[IndexFile], out: OutputConfig, name: str, desc: str, when: str
) -> Path:
    """Write every planned index file, remove the ones a previous build left behind."""
    cap = out.index_max_entries
    within_cap = cap <= 0 or all(f.entries <= cap for f in files)
    written: set[tuple[int, int] | None] = set()
    for index in files:
        target = out.output_dir.joinpath(*index.dirs, INDEX_NAME)
        target.parent.mkdir(parents=True, exist_ok=True)
        text = render_index_file(index, len(files), name, desc, out, when, within_cap)
        target.write_text(text, encoding="utf-8", newline="\n")
        written.add(_file_id(target))

    for stale in index_files(out):
        if _file_id(stale) not in written:
            stale.unlink()
            prune_empty_dirs(stale.parent, out.output_dir)

    largest = max(files, key=lambda f: f.entries)
    if len(files) > 1:
        log.info(
            "Wrote %d index files, largest %s with %d entries (cap %d)",
            len(files),
            largest.rel_path,
            largest.entries,
            cap,
        )
    for index in files:
        if cap > 0 and index.entries > cap:
            why = (
                "its sections and the pages directly in it are more than the cap"
                if index.children
                else "it has no sub-sections to split by"
            )
            log.warning(
                "%s has %d entries, over the cap of %d: %s",
                index.rel_path,
                index.entries,
                cap,
                why,
            )
    return out.output_dir / INDEX_NAME


def write_outputs(
    docs: list[Document], out: OutputConfig, *, name: str, description: str, when: str
) -> Path:
    """Write pages/, the index file(s), and (optionally) llms-full.txt.

    Returns the path of the top-level llms.txt. Raises `OutputError`, before writing
    anything, if a section index would have to be written through a symbolic link.
    """
    pages_root = out.output_dir / out.pages_dir

    entries: list[tuple[Document, str]] = []
    used: dict[str, str] = {}
    for doc in docs:
        slug = slug_for(doc.url)
        if slug in used and used[slug] != doc.url:
            slug += "-" + hashlib.sha1(doc.url.encode()).hexdigest()[:6]
        used[slug] = doc.url
        entries.append((doc, slug))

    # Plan and check the index files first: nothing is written if the plan cannot be.
    index_plan = plan_indexes(entries, out)
    check_index_targets(index_plan, out)

    pages_root.mkdir(parents=True, exist_ok=True)
    expected: set[Path] = set()
    expected_ids: set[tuple[int, int] | None] = set()
    for doc, slug in entries:
        target = pages_root / f"{slug}{out.page_ext}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_page(doc, when), encoding="utf-8", newline="\n")
        expected.add(target.resolve())
        expected_ids.add(_file_id(target))

    # Remove pages that no longer exist on the site (only inside our pages dir). A file just
    # written is never stale, however the directory above it is spelled on disk.
    removed = 0
    for stale in pages_root.rglob(f"*{out.page_ext}"):
        if stale.resolve() not in expected and _file_id(stale) not in expected_ids:
            stale.unlink()
            removed += 1
    if removed:
        log.info("Removed %d stale page files", removed)

    index_path = _write_indexes(index_plan, out, name, description, when)

    full_path = out.output_dir / "llms-full.txt"
    if not out.write_full and full_path.exists():
        full_path.unlink()  # left by a build that had write_full on; it would only go stale
        log.info("Removed %s (output.write_full is off)", full_path)
    if out.write_full:
        full = [f"# {name}", ""]
        if description:
            full += [f"> {description}", ""]
        skip = tuple(out.skip_crumbs)
        ordered = sorted(
            entries,
            key=lambda t: (section_for(t[0], skip, out.section_depth).lower(), t[0].title.lower()),
        )
        for doc, _ in ordered:
            full += ["", "---", "", render_page(doc, when)]
        full_path.write_text("\n".join(full), encoding="utf-8", newline="\n")

    log.info("Wrote %s (%d pages)", index_path, len(entries))
    return index_path
