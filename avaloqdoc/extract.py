"""HTML → clean Markdown for one documentation page."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin

from bs4 import BeautifulSoup, NavigableString, Tag
from markdownify import MarkdownConverter

from avaloqdoc.config import ExtractConfig


@dataclass
class Document:
    url: str
    title: str
    markdown: str
    breadcrumbs: list[str] = field(default_factory=list)
    summary: str = ""

    @property
    def is_empty(self) -> bool:
        return not self.markdown.strip()


def _first_text(soup: BeautifulSoup, selectors: list[str]) -> str:
    for sel in selectors:
        el = soup.select_one(sel)
        if el is not None:
            text = " ".join(el.get_text(" ", strip=True).split())
            if text:
                return text
    return ""


def _breadcrumbs(soup: BeautifulSoup, selector: str | None) -> list[str]:
    if not selector:
        return []
    crumbs = [el.get_text(" ", strip=True) for el in soup.select(selector)]
    return [c for c in crumbs if c]


def _pick_container(soup: BeautifulSoup, cfg: ExtractConfig) -> Tag:
    for sel in cfg.content_selectors:
        candidates = soup.select(sel)
        if not candidates:
            continue
        best = max(candidates, key=lambda el: len(el.get_text(" ", strip=True)))
        if len(best.get_text(" ", strip=True)) >= cfg.min_content_chars:
            return best
    return soup.body or soup


def _absolutize(container: Tag, base_url: str) -> None:
    for a in container.find_all("a", href=True):
        a["href"] = urljoin(base_url, str(a["href"]))
    for img in container.find_all("img", src=True):
        img["src"] = urljoin(base_url, str(img["src"]))


_LANG_CLASS = re.compile(r"(?:language|lang)-([A-Za-z0-9_+#.-]{1,24})")
_LANG_ALIAS = {"yml": "yaml", "js": "javascript", "ts": "typescript", "shell": "bash", "sh": "bash"}


def language_of(pre: Tag) -> str:
    """Language named by a `language-x` / `lang-x` class on a <pre> or its <code> child.

    The Avaloq pages put the class on the <code> child. Case and the common aliases are
    folded so one language gets one fence tag. Empty string if the source names none.
    """
    for el in (pre, pre.find("code")):
        if not isinstance(el, Tag):
            continue
        for cls in el.get("class") or []:
            m = _LANG_CLASS.fullmatch(cls)
            if m:
                lang = m.group(1).lower()
                return _LANG_ALIAS.get(lang, lang)
    return ""


# Block-level tags that some sources put inside a <pre>; each one starts and ends a line.
_LINE_TAGS = frozenset({"p", "div", "li", "tr"})
# Parents whose content markdownify writes on a single line. A fence there is joined with its
# code, so a language tag would read as the first word of the code.
_ONE_LINE_PARENTS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "dt"})
_CELLS = ("td", "th")


def code_lines(pre: Tag) -> list[str]:
    """Non-blank lines of a <pre>.

    A <br> is a line break, a block tag inside the <pre> (`<p>`, `<div>`, ...) is a line of
    its own, and comments are not code.
    """
    parts: list[str] = []

    def walk(node: Tag) -> None:
        for child in node.children:
            if isinstance(child, Tag):
                if child.name == "br":
                    parts.append("\n")
                elif child.name in _LINE_TAGS:
                    parts.append("\n")
                    walk(child)
                    parts.append("\n")
                else:
                    walk(child)
            elif type(child) is NavigableString:  # not Comment, CData, ...
                parts.append(str(child))

    walk(pre)
    return [ln for ln in "".join(parts).splitlines() if ln.strip()]


def needs_html_table(table: Tag) -> bool:
    """True if a cell of this table (or of a table nested in it) holds multi-line code.

    A Markdown pipe table keeps each row on one line, so code in a cell loses its line
    breaks and indentation. Such a table is written as an HTML skeleton instead.
    """
    return any(len(code_lines(pre)) > 1 for pre in table.find_all("pre"))


def _block_cell(cell: Tag, is_html_table: Callable[[Tag], bool]) -> bool:
    """Is `cell` written as a block of its own: a real cell of an HTML-skeleton table?

    Not if its table stays a pipe table, and not if it sits inside another cell of the same
    table (malformed HTML): markdownify flattens such a cell onto one line.
    """
    table = cell.find_parent("table")
    if table is None or not is_html_table(table):
        return False
    for wrapper in ("caption", *_CELLS):  # a cell inside a caption or another cell of this table
        enclosing = cell.find_parent(wrapper)
        if enclosing is not None and enclosing.find_parent("table") is table:
            return False
    return True


def fence_language(
    pre: Tag,
    is_html_table: Callable[[Tag], bool] = needs_html_table,
    block_cell: Callable[[Tag], bool] | None = None,
) -> str:
    """The tag the fence of `pre` gets: its language, or "" where a tag must not be written.

    No tag where the fence is joined onto one line with its code: anywhere below a heading or
    a `<dt>`, and in a table cell that is not written as a block. A real cell of an
    HTML-skeleton table is a block, so a fence there is a real fence and is tagged (unless
    the whole table sits in a heading, which flattens it too).
    """
    is_block = block_cell or (lambda cell: _block_cell(cell, is_html_table))
    for parent in pre.parents:
        if parent.name in _ONE_LINE_PARENTS:
            return ""
        if parent.name in _CELLS and not is_block(parent):
            return ""
    return language_of(pre)


def _drop_colspans_that_raise(soup: Tag) -> None:
    """Remove `colspan` values on which markdownify itself raises.

    markdownify accepts a value when `str.isdigit()` is true and then calls `int()`; for a
    superscript digit or a run of thousands of digits that raises and the page would not
    convert at all. Every value markdownify can read is left exactly as it is.
    """
    for cell in soup.find_all(_CELLS):
        value = cell.get("colspan")
        if isinstance(value, str) and value.isdigit():
            try:
                int(value)
            except ValueError:
                del cell["colspan"]


def _plain_count(value: object) -> int | None:
    """A rowspan/colspan value as a number, or None if it is not a short run of ASCII digits."""
    text = str(value or "")
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 4 else None


class _Converter(MarkdownConverter):
    """markdownify with fence language tags and line-preserving tables.

    Two rules, both measured on the full corpus:

    * A fence gets the language its source names, except where markdownify joins it onto one
      line with its code (`fence_language`).
    * A table with multi-line code in a cell becomes `<table>/<tr>/<td>` lines whose cells
      hold ordinary Markdown, so the code stays a fenced block with its line breaks.
    """

    def __init__(self) -> None:
        super().__init__(
            heading_style="ATX",
            bullets="-",
            escape_underscores=False,
            code_language_callback=self._fence_language,
        )
        self._html_tables: dict[int, bool] = {}

    def convert_soup(self, soup: Tag) -> str:
        # The cache is keyed by object identity, which is only meaningful within one tree.
        self._html_tables.clear()
        _drop_colspans_that_raise(soup)
        return super().convert_soup(soup)

    def _is_html_table(self, table: Tag) -> bool:
        key = id(table)
        if key not in self._html_tables:
            self._html_tables[key] = needs_html_table(table)
        return self._html_tables[key]

    def _fence_language(self, pre: Tag) -> str:
        # While a skeleton cell is being converted it is named <div> (`_block_markdown`), so
        # any <td>/<th> still visible above a <pre> here is one that markdownify flattens.
        return fence_language(pre, self._is_html_table, block_cell=lambda _cell: False)

    def process_tag(self, node: Tag, parent_tags: set[str] | None = None) -> str:
        if node.name == "table" and self._is_html_table(node):
            return self._html_table(node)
        return super().process_tag(node, parent_tags=parent_tags)

    def _block_markdown(self, el: Tag, *, as_div: bool) -> str:
        """Convert an element as block-level Markdown.

        A cell is renamed to <div> for the call (`as_div`): as a <td> it would switch its
        children to single-line output.
        """
        name = el.name
        if as_div:
            el.name = "div"
        try:
            return MarkdownConverter.process_tag(self, el, parent_tags=set()).strip()
        finally:
            el.name = name

    def _html_table(self, table: Tag) -> str:
        """The table as `<table>/<tr>/<td>` lines with Markdown in the cells.

        Everything inside the table is written: rows and cells wherever they sit (with or
        without `<thead>`/`<tbody>`/`<tr>` around them), every caption, and text or elements
        that the source put outside any cell. Nothing is dropped for being in the wrong place.
        """
        # Captions first, wherever the source put them. They are converted in place, so that
        # the fence rule still sees what is above the table, and skipped by the walk below.
        # A caption inside a cell or inside another caption is part of that one and is
        # converted with it, not here.
        own = [
            c
            for c in table.find_all("caption")
            if c.find_parent(["table", "caption", *_CELLS]) is table
        ]
        captions: list[str] = []
        for caption in own:
            text = self._block_markdown(caption, as_div=True)
            if text:
                captions.extend([text, ""])
        lines: list[str] = ["<table>"]

        def structural(node: Tag) -> bool:
            """Does `node` hold rows, cells or a caption of this table (not of a nested one)?"""
            parts = node.find_all(["tr", "caption", *_CELLS])
            return any(d.find_parent("table") is table for d in parts)

        def loose(text: str) -> None:
            if text:
                lines.extend(["", text, ""])

        def emit(node: Tag) -> None:
            for child in node.children:
                if isinstance(child, Tag):
                    if child.name == "caption":
                        continue  # written before the table, above
                    if child.name == "tr":
                        lines.append("<tr>")
                        emit(child)
                        lines.append("</tr>")
                    elif child.name in _CELLS:
                        lines.append(self._cell(child))
                    elif child.name != "table" and structural(child):
                        emit(child)  # <thead>, <tbody>, <tfoot>, <form>, ...: a wrapper
                    else:  # an element outside any cell: keep its content
                        loose(self.process_tag(child, parent_tags=set()).strip())
                elif type(child) is NavigableString and child.strip():
                    loose(self.process_text(child, parent_tags=set()).strip())

        emit(table)
        lines.append("</table>")
        return "\n\n" + "\n".join([*captions, *lines]) + "\n\n"

    def _cell(self, cell: Tag) -> str:
        spans = "".join(
            f' {attr}="{count}"'
            for attr in ("rowspan", "colspan")
            if (count := _plain_count(cell.get(attr))) is not None and count > 1
        )
        body = self._block_markdown(cell, as_div=True)
        tag = cell.name
        # Blank lines around the body: Markdown inside an HTML block needs them.
        return f"<{tag}{spans}>\n\n{body}\n\n</{tag}>" if body else f"<{tag}{spans}></{tag}>"


def to_markdown(container: Tag) -> str:
    """Markdown for one content container.

    The container is serialised and re-parsed by markdownify, exactly as the plain
    `markdownify()` call this replaces did, so pages without tagged code or code-bearing
    tables convert to the same text as before.
    """
    return _Converter().convert(str(container))


_BLANKS = re.compile(r"\n{3,}")
_TRAILING_WS = re.compile(r"[ \t]+\n")


def tidy_markdown(md: str) -> str:
    md = md.replace("\r\n", "\n").replace("\xa0", " ")
    md = _TRAILING_WS.sub("\n", md)
    md = _BLANKS.sub("\n\n", md)
    return md.strip() + "\n"


_ORDERED_ITEM = re.compile(r"^\d+[.)]\s")


def summarize(md: str, limit: int = 200) -> str:
    """First plain paragraph of the markdown, clipped to `limit` chars."""
    for block in md.split("\n\n"):
        line = " ".join(block.split())
        if not line or line.startswith(("#", "|", "```", "- ", "* ", "!")):
            continue
        if _ORDERED_ITEM.match(line):
            continue
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)  # drop link targets
        line = line.replace("*", "").replace("`", "")
        if len(line) > limit:
            cut = line[: limit - 1].rsplit(" ", 1)[0]
            line = cut + "…"
        return line
    return ""


def _prepare(html: str, url: str, cfg: ExtractConfig) -> tuple[Tag, str, list[str]]:
    """Parse, strip and pick: (content container, title, breadcrumbs)."""
    soup = BeautifulSoup(html, "lxml")
    breadcrumbs = _breadcrumbs(soup, cfg.breadcrumb_selector)
    title = _first_text(soup, cfg.title_selectors) or url

    for sel in cfg.strip_selectors:
        for el in soup.select(sel):
            el.decompose()

    container = _pick_container(soup, cfg)
    _absolutize(container, url)
    # Drop the page's own H1 if it duplicates the title; we re-add it in the output.
    h1 = container.find("h1")
    if h1 is not None and h1.get_text(" ", strip=True) == title:
        h1.decompose()
    return container, title, breadcrumbs


def content_container(html: str, url: str, cfg: ExtractConfig) -> Tag:
    """The element `extract_document` converts, after stripping (for measurement tools)."""
    return _prepare(html, url, cfg)[0]


def extract_document(html: str, url: str, cfg: ExtractConfig) -> Document:
    """Extract the main content of `html` as Markdown."""
    container, title, breadcrumbs = _prepare(html, url, cfg)
    md = tidy_markdown(to_markdown(container))
    return Document(
        url=url, title=title, markdown=md, breadcrumbs=breadcrumbs, summary=summarize(md)
    )
