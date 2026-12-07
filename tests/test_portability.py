"""What keeps the tool and its tests the same on Windows as on macOS and Linux, checked in the
source, since the suite is developed on one system and run on another.

On the first run on Windows (2026-10-02, issue #38) 114 tests failed that pass on macOS. The
causes that can be seen in the source are forbidden here: text read or written with the
system's own encoding (cp950 on that laptop), a path turned into text with the system's own
separator, and text files written with the system's own line end.

The source checks are tried on planted lines (`FORBIDDEN`, `ALLOWED`): a check that is
weakened stays green on clean code. What the source cannot show (a mode kept in a variable)
is refused when a test reaches it, by `unix_line_ends_checked` in conftest.py.
"""

import ast
import inspect
import os
import re
import shutil
import sqlite3
import sys
import warnings
from dataclasses import replace
from pathlib import Path

import conftest
import pytest

ROOT = Path(__file__).resolve().parent.parent


def sources(folder):
    """The Python files in `folder` and in every folder below it."""
    return sorted(folder.rglob("*.py"))


PACKAGE = sources(ROOT / "avaloqdoc")
SCRIPTS = sources(ROOT / "scripts")
TESTS = sources(ROOT / "tests")

TEMPORARY = ("NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile")
NEVER_TEXT = ("zipfile", "tarfile", "sqlite3", "webbrowser", "os")  # `x.open(...)` of these
BINARY_UNLESS_T = ("gzip", "bz2", "lzma")  # their `open` is text only with a "t" in the mode
MODULES_WITH_OPEN = (*BINARY_UNLESS_T, "io", "codecs", "tokenize")  # `x.open(file, mode)`
SUBPROCESS = ("run", "check_output", "check_call", "call", "Popen")
LOGGING = ("debug", "info", "warning", "error", "exception", "critical", "log")
NO_SEPARATOR = ("name", "stem", "suffix")  # of a path: text without a separator


def name_and_owner(node):
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name, getattr(getattr(func, "value", None), "id", "")


def calls(tree):
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def keyword(node, name):
    for kw in node.keywords:
        if kw.arg == name:
            return kw.value
    return None


def is_constant(value, wanted):
    return isinstance(value, ast.Constant) and value.value == wanted


def modes(node):
    """The mode strings an `open`-like call names, positional or by keyword."""
    found = [a.value for a in node.args[:2] if isinstance(a, ast.Constant)]
    found += [k.value.value for k in node.keywords if k.arg == "mode" and hasattr(k.value, "value")]
    return [m for m in found if isinstance(m, str) and m and set(m) <= set("rwxab+t")]


def mode_not_written_out(node):
    """True if an `open`-like call takes its mode from a variable: it may be one that writes."""
    name, owner = name_and_owner(node)
    method_of_a_path = (
        name == "open" and isinstance(node.func, ast.Attribute) and owner not in MODULES_WITH_OPEN
    )
    positional = node.args[0:1] if method_of_a_path else node.args[1:2]  # `p.open(mode)`
    by_keyword = keyword(node, "mode")
    return any(not isinstance(m, ast.Constant) for m in (*positional, by_keyword) if m is not None)


def opens_a_file(node):
    """True if the call is an `open` of a file that can be a text file."""
    name, owner = name_and_owner(node)
    if name == "open":
        if owner in NEVER_TEXT:
            return False
        if owner in BINARY_UNLESS_T:
            return any("t" in m for m in modes(node)) or mode_not_written_out(node)
        return True
    if name in TEMPORARY:  # binary unless a mode says otherwise
        return bool(modes(node)) or mode_not_written_out(node)
    return name == "fdopen"


def text_mode(node):
    """False if an `open`-like call names a binary mode."""
    return not any("b" in m for m in modes(node))


def encoding_faults(tree, tool):
    """Lines that read or write text without naming the encoding.

    Without `encoding=`, Python uses the system's code page on Windows (cp950 on the company
    laptops). `encoding=None` or a looked-up locale encoding is the same thing, so the value
    must be a name written out, and in the tool that name is "utf-8"."""
    found = []
    for node in calls(tree):
        name, _owner = name_and_owner(node)
        as_text = (
            keyword(node, "text") or keyword(node, "universal_newlines") or keyword(node, "errors")
        )
        text_io = (
            name in ("read_text", "write_text", "TextIOWrapper")
            or name.endswith("FileHandler")
            or (opens_a_file(node) and text_mode(node))
            or (name in SUBPROCESS and as_text is not None and not is_constant(as_text, False))
            or (name == "basicConfig" and keyword(node, "filename") is not None)
        )
        if not text_io:
            continue
        encoding = keyword(node, "encoding")
        named = isinstance(encoding, ast.Constant) and isinstance(encoding.value, str)
        # a test may write a file in another encoding on purpose; the tool writes UTF-8 only
        if not named or (tool and encoding.value != "utf-8"):
            found.append(node.lineno)
    return found


def line_end_faults(tree):
    """Lines of the tool that write a text file without `newline="\\n"`.

    Without it, text mode writes CR LF on Windows: a build there would not give the bytes a
    build on macOS gives. `logging.FileHandler` and `logging.basicConfig(filename=...)` take
    no `newline` at all: the tool's log file is opened by a handler of its own
    (`cli._LogFile`)."""
    found = []
    for node in calls(tree):
        name, _owner = name_and_owner(node)
        writes_text = any(conftest.writes_text(m) for m in modes(node))
        may_write = writes_text or (mode_not_written_out(node) and text_mode(node))
        takes_no_newline = (
            name.endswith("FileHandler")
            or (name == "basicConfig" and keyword(node, "filename") is not None)
            or name in ("dictConfig", "fileConfig")  # a file handler by its name in a text
        )
        needs_newline = name in ("write_text", "TextIOWrapper") or (
            opens_a_file(node) and may_write
        )
        if takes_no_newline or (needs_newline and not is_constant(keyword(node, "newline"), "\n")):
            found.append(node.lineno)
    return found


def path_text_faults(tree):
    """Lines that turn a relative path into text with the system's separator.

    `str(p.relative_to(root))` is `a\\b` on Windows; `.as_posix()` is `a/b` everywhere. The
    manifest and the indexes are carried between machines, and the tests compare such text
    with `a/b`. Seen: `str()`, `os.fspath()`, `format()`, `%`, `print()`, a logging call
    and an f-string around a `relative_to(...)`, also with more path steps after it
    (`.parent`, `.with_suffix()`, `/ "x"`, `Path(...)`), also when the path was given a name
    first (`rel = p.relative_to(root)`, then `str(rel)`), and every `os.path.relpath`. What
    the source cannot show at all, `test_paths_as_text_on_a_windows_path` tries on the three
    places where the tool makes such text."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def followed(node):
        """`node` and what is still a path above it: `.x`, `.x(...)`, `... / "x"`, `Path(...)`.
        Returns the last such node, whether it is text without a separator by then, and
        whether it is the tuple of the path's parts."""
        top, safe, parts = node, False, False
        while True:
            parent = parents.get(top)
            if isinstance(parent, ast.Attribute) and parent.value is top:
                safe = safe or parent.attr == "as_posix" or parent.attr in NO_SEPARATOR
                parts = parts or parent.attr == "parts"
            elif isinstance(parent, ast.Call) and parent.func is top:
                pass
            elif (
                isinstance(parent, ast.Call)
                and top in parent.args
                and name_and_owner(parent)[0].endswith("Path")
            ):
                pass
            elif isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div):
                pass
            else:
                return top, safe, parts
            top = parent

    def becomes_text(top, parts):
        user = parents.get(top)
        if isinstance(user, ast.Tuple):  # `"%s in %s" % (path, folder)`
            top, user = user, parents.get(user)
        called = name_and_owner(user)[0] if isinstance(user, ast.Call) and top in user.args else ""
        if parts:  # a tuple of names: text with a separator only when a text joins them
            joined_by = getattr(user.func, "value", None) if called == "join" else None
            harmless = getattr(joined_by, "attr", "") == "path" or is_constant(joined_by, "/")
            return called == "join" and not harmless  # not `os.path.join`, not `"/".join`
        return (
            isinstance(user, ast.FormattedValue)
            or (isinstance(user, ast.BinOp) and isinstance(user.op, ast.Mod) and user.right is top)
            or called in ("str", "fspath", "format", "print", *LOGGING)
        )

    found = []
    named = set()  # the names a relative path was given: `rel = p.relative_to(root)`
    for node in calls(tree):
        name, _owner = name_and_owner(node)
        if name == "relpath":
            found.append(node.lineno)
        if name != "relative_to":
            continue
        top, safe, parts = followed(node)
        if not safe and becomes_text(top, parts):
            found.append(node.lineno)
        holder = parents.get(top)
        if (
            not safe
            and not parts
            and isinstance(holder, ast.Assign | ast.AnnAssign | ast.NamedExpr)
        ):
            targets = holder.targets if isinstance(holder, ast.Assign) else [holder.target]
            named.update(target.id for target in targets if isinstance(target, ast.Name))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in named:
            top, safe, parts = followed(node)
            if not safe and becomes_text(top, parts):
                found.append(node.lineno)
    return found


def separator_faults(tree):
    """Lines of the tool that build a path as text: `os.path.join(...)`, `os.sep`. The tool
    builds its paths with `pathlib` and makes text of them with `.as_posix()`; text put
    together with the system's separator is `a\\b` on Windows."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in ("sep", "altsep", "pathsep"):
            found.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == "join":
            if getattr(node.value, "attr", "") == "path":
                found.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.module in ("os", "os.path"):
            if any(alias.name in ("sep", "altsep", "join") for alias in node.names):
                found.append(node.lineno)
    return found


OPENERS = ("open", "fdopen", "TextIOWrapper", *TEMPORARY)


def alias_faults(tree):
    """Lines of the tool that take `open` (or another way to a text file) under a name of
    their own: `_write = open`, `from io import open as o`, `partial(open, ...)`,
    `import _io`. The checks above know these calls by their names, and the refusal in
    conftest.py reaches only what is called after it was installed."""
    called = {id(node.func) for node in calls(tree)}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in OPENERS and (alias.asname or alias.name == "open"):
                    found.append(node.lineno)
        elif isinstance(node, ast.Import):
            if any(alias.name in ("_io", "_pyio") for alias in node.names):
                found.append(node.lineno)
        elif isinstance(node, ast.Name | ast.Attribute) and id(node) not in called:
            name = node.id if isinstance(node, ast.Name) else node.attr
            loaded = isinstance(node.ctx, ast.Load)
            if name in OPENERS and loaded:
                found.append(node.lineno)
    return found


def faults_in(path, check, **kwargs):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    inside = path.is_relative_to(ROOT)
    name = path.relative_to(ROOT).as_posix() if inside else path.name
    return [f"{name}:{line}" for line in check(tree, **kwargs)]


@pytest.mark.parametrize("path", [*PACKAGE, *SCRIPTS, *TESTS], ids=lambda p: p.name)
def test_text_is_read_and_written_as_utf8_by_name(path):
    assert faults_in(path, encoding_faults, tool=path not in TESTS) == []


@pytest.mark.parametrize("path", [*PACKAGE, *SCRIPTS], ids=lambda p: p.name)
def test_the_tool_writes_its_text_files_with_unix_line_ends(path):
    assert faults_in(path, line_end_faults) == []
    assert faults_in(path, alias_faults) == []


@pytest.mark.parametrize("path", [*PACKAGE, *SCRIPTS, *TESTS], ids=lambda p: p.name)
def test_a_relative_path_becomes_text_with_forward_slashes(path):
    assert faults_in(path, path_text_faults) == []
    if path not in TESTS:
        assert faults_in(path, separator_faults) == []


def test_the_source_checks_read_every_file_they_are_meant_for(tmp_path):
    def files_of(test):
        return {path for mark in test.pytestmark for path in mark.args[1]}

    everything = {*PACKAGE, *SCRIPTS, *TESTS}
    assert files_of(test_text_is_read_and_written_as_utf8_by_name) == everything
    assert files_of(test_a_relative_path_becomes_text_with_forward_slashes) == everything
    tool = files_of(test_the_tool_writes_its_text_files_with_unix_line_ends)
    assert tool == {*PACKAGE, *SCRIPTS}
    for known in ("avaloqdoc/cli.py", "avaloqdoc/state.py", "scripts/measure_corpus.py"):
        assert ROOT / known in tool
    assert {ROOT / "tests" / "conftest.py", Path(__file__).resolve()} <= set(TESTS)
    # a module in a folder of the package is read too
    nested = tmp_path / "package" / "sub" / "deeper" / "module.py"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"")
    (tmp_path / "package" / "top.py").write_bytes(b"")
    (tmp_path / "package" / "notes.txt").write_bytes(b"")
    assert sources(tmp_path / "package") == [nested, tmp_path / "package" / "top.py"]


# ── the source checks, tried on planted lines ───────────────────────────────

ENCODING, LINE_END, PATH_TEXT, ALIAS = "encoding", "line end", "path as text", "alias"
ENCODING_IN_A_TEST, SEPARATOR = "encoding in a test", "separator"

FORBIDDEN = [
    (ENCODING, "open(p)"),
    (ENCODING, "open(p, 'w')"),
    (ENCODING, "open(p, mode='w')"),
    (ENCODING, "open(p, encoding=None)"),
    (ENCODING, "open(p, encoding=locale.getpreferredencoding())"),
    (ENCODING, "open(p, encoding='cp1252')"),  # in the tool
    (ENCODING, "p.open()"),
    (ENCODING, "p.read_text()"),
    (ENCODING, "p.write_text(s)"),
    (ENCODING, "p.write_text(s, encoding=None)"),
    (ENCODING, "os.fdopen(fd, 'w')"),
    (ENCODING, "logging.FileHandler(p)"),
    (ENCODING, "logging.handlers.RotatingFileHandler(p)"),
    (ENCODING, "logging.basicConfig(filename=p)"),
    (ENCODING, "io.TextIOWrapper(raw)"),
    (ENCODING, "gzip.open(p, 'rt')"),
    (ENCODING, "gzip.open(p, MODE)"),
    (ENCODING, "io.open(p)"),
    (ENCODING, "subprocess.run(cmd, text=True)"),
    (ENCODING, "subprocess.check_output(cmd, universal_newlines=True)"),
    (ENCODING, "subprocess.Popen(cmd, text=flag)"),
    (ENCODING, "subprocess.run(cmd, errors='replace')"),
    (ENCODING, "tempfile.NamedTemporaryFile('w')"),
    (ENCODING, "tempfile.TemporaryFile('w')"),
    (ENCODING, "tempfile.SpooledTemporaryFile(mode='w')"),
    (ENCODING, "subprocess.call(cmd, text=True)"),
    (ENCODING, "subprocess.check_call(cmd, text=True)"),
    (ENCODING_IN_A_TEST, "open(p, encoding=None)"),
    (ENCODING_IN_A_TEST, "p.read_text()"),
    (ENCODING_IN_A_TEST, "subprocess.run(cmd, text=True)"),
    (LINE_END, "p.write_text(s, encoding='utf-8')"),
    (LINE_END, "p.write_text(s, encoding='utf-8', newline='')"),
    (LINE_END, "p.write_text(s, encoding='utf-8', newline=None)"),
    (LINE_END, "p.write_text(s, encoding='utf-8', newline='\\r\\n')"),
    (LINE_END, "open(p, 'w', encoding='utf-8')"),
    (LINE_END, "open(p, 'wt', encoding='utf-8')"),
    (LINE_END, "open(p, 'a', encoding='utf-8')"),
    (LINE_END, "open(p, 'x', encoding='utf-8')"),
    (LINE_END, "open(p, 'r+', encoding='utf-8')"),
    (LINE_END, "open(p, 'w+', encoding='utf-8')"),
    (LINE_END, "open(p, mode='w', encoding='utf-8')"),
    (LINE_END, "open(p, MODE, encoding='utf-8')"),
    (LINE_END, "open(p, mode=self.mode, encoding='utf-8')"),
    (LINE_END, "p.open('w', encoding='utf-8')"),
    (LINE_END, "p.open(MODE, encoding='utf-8')"),
    (LINE_END, "os.fdopen(fd, 'w', encoding='utf-8')"),
    (LINE_END, "os.fdopen(fd, self.MODE, encoding='utf-8')"),
    (LINE_END, "gzip.open(p, 'wt', encoding='utf-8')"),
    (LINE_END, "io.open(p, MODE, encoding='utf-8')"),
    (LINE_END, "tempfile.NamedTemporaryFile('w', encoding='utf-8')"),
    (LINE_END, "io.TextIOWrapper(raw, encoding='utf-8')"),
    (LINE_END, "logging.FileHandler(p, encoding='utf-8')"),
    (LINE_END, "logging.handlers.RotatingFileHandler(p, encoding='utf-8')"),
    (LINE_END, "logging.basicConfig(filename=p, encoding='utf-8')"),
    (LINE_END, "logging.config.dictConfig(settings)"),
    (LINE_END, "logging.config.fileConfig(p, encoding='utf-8')"),
    (LINE_END, "tempfile.TemporaryFile('w', encoding='utf-8')"),
    (LINE_END, "tempfile.SpooledTemporaryFile(mode='w', encoding='utf-8')"),
    (ALIAS, "_write = open"),
    (ALIAS, "write = io.open"),
    (ALIAS, "from builtins import open as _o"),
    (ALIAS, "from io import open"),
    (ALIAS, "from io import open as _iopen"),
    (ALIAS, "from io import TextIOWrapper as _W"),
    (ALIAS, "from os import fdopen as _f"),
    (ALIAS, "from tempfile import NamedTemporaryFile as _T"),
    (ALIAS, "import _io"),
    (ALIAS, "save = functools.partial(open, mode='w', encoding='utf-8')"),
    (ALIAS, "make = partial(io.TextIOWrapper, encoding='utf-8')"),
    (ALIAS, "run(opener=open)"),
    (ALIAS, "handlers = {'text': open}"),
    (PATH_TEXT, "str(p.relative_to(r))"),
    (PATH_TEXT, "os.fspath(p.relative_to(r))"),
    (PATH_TEXT, "f'{p.relative_to(r)}'"),
    (PATH_TEXT, "f'{p.relative_to(r)!s:>20}'"),
    (PATH_TEXT, "'{}'.format(p.relative_to(r))"),
    (PATH_TEXT, "str(p.relative_to(r).with_suffix('.md'))"),
    (PATH_TEXT, "str(p.relative_to(r).parent / p.name)"),
    (PATH_TEXT, "str(p.relative_to(r).parent)"),
    (PATH_TEXT, "os.path.relpath(p, r)"),
    (PATH_TEXT, "'%s' % p.relative_to(r)"),
    (PATH_TEXT, "'%s in %s' % (p.relative_to(r), r)"),
    (PATH_TEXT, "print(p.relative_to(r))"),
    (PATH_TEXT, "print('removed', p.relative_to(r).parent)"),
    (PATH_TEXT, "log.info('wrote %s', p.relative_to(r))"),
    (PATH_TEXT, "logging.warning('%s', p.relative_to(r))"),
    (PATH_TEXT, "str(Path(p.relative_to(r)))"),
    (PATH_TEXT, "str(PurePath(p.relative_to(r)) / 'x')"),
    (PATH_TEXT, "os.sep.join(p.relative_to(r).parts)"),
    (PATH_TEXT, "'\\\\'.join(p.relative_to(r).parts)"),
    (PATH_TEXT, "sep.join(p.relative_to(r).parts)"),
    (PATH_TEXT, "'%s' % Path(p.relative_to(r))"),
    (PATH_TEXT, "rel = p.relative_to(r)\nname = str(rel)"),
    (PATH_TEXT, "rel = p.relative_to(r)\nfound.append((str(rel), p))"),
    (PATH_TEXT, "rel = p.relative_to(r).with_suffix('.md')\nprint(f'wrote {rel}')"),
    (PATH_TEXT, "rel: Path = p.relative_to(r)\nlog.info('%s', rel.parent)"),
    (PATH_TEXT, "if (rel := p.relative_to(r)).name:\n    text = '%s' % (rel,)"),
    (SEPARATOR, "os.path.join('data', 'raw', name)"),
    (SEPARATOR, "'data' + os.sep + name"),
    (SEPARATOR, "os.path.sep.join(names)"),
    (SEPARATOR, "from os.path import join"),
    (SEPARATOR, "from os import sep"),
]
ALLOWED = [
    (ENCODING, "open(p, encoding='utf-8')"),
    (ENCODING, "open(p, 'rb')"),
    (ENCODING, "open(p, mode='wb')"),
    (ENCODING, "p.read_text(encoding='utf-8')"),
    (ENCODING, "p.read_bytes()"),
    (ENCODING, "gzip.open(p)"),
    (ENCODING, "gzip.open(p, 'rb')"),
    (ENCODING, "sqlite3.connect(p)"),
    (ENCODING, "os.open(p, os.O_RDONLY)"),
    (ENCODING, "webbrowser.open(url)"),
    (ENCODING, "subprocess.run(cmd)"),
    (ENCODING, "subprocess.run(cmd, text=True, encoding='utf-8')"),
    (ENCODING, "subprocess.check_output(cmd, universal_newlines=False)"),
    (ENCODING, "tempfile.NamedTemporaryFile()"),
    (ENCODING, "logging.FileHandler(p, encoding='utf-8')"),
    (LINE_END, "p.write_text(s, encoding='utf-8', newline='\\n')"),
    (LINE_END, "open(p, 'w', encoding='utf-8', newline='\\n')"),
    (LINE_END, "open(p, MODE, encoding='utf-8', newline='\\n')"),
    (LINE_END, "open(p, 'wb')"),
    (LINE_END, "open(p, encoding='utf-8')"),
    (LINE_END, "open(p, 'r', encoding='utf-8')"),
    (LINE_END, "p.open(encoding='utf-8')"),
    (LINE_END, "os.fdopen(fd, 'w', encoding='utf-8', newline='\\n')"),
    (LINE_END, "os.fdopen(fd, 'wb')"),
    (LINE_END, "gzip.open(p, 'wb')"),
    (LINE_END, "p.read_text(encoding='utf-8')"),
    (LINE_END, "tempfile.NamedTemporaryFile()"),
    (PATH_TEXT, "p.relative_to(r).as_posix()"),
    (PATH_TEXT, "str(p.relative_to(r).as_posix())"),
    (PATH_TEXT, "f'{p.relative_to(r).as_posix()}'"),
    (PATH_TEXT, "f'{p.relative_to(r).with_suffix(\".md\").as_posix()}'"),
    (PATH_TEXT, "str(p.relative_to(r).name)"),
    (PATH_TEXT, "str(p)"),
    (PATH_TEXT, "rel = p.relative_to(r)"),
    (PATH_TEXT, "p.relative_to(r) == q"),
    (PATH_TEXT, "len(p.relative_to(r).parts)"),
    (PATH_TEXT, "print(p.relative_to(r).as_posix())"),
    (PATH_TEXT, "log.info('wrote %s', p.relative_to(r).as_posix())"),
    (PATH_TEXT, "'%s' % p.relative_to(r).as_posix()"),
    (PATH_TEXT, "n % len(p.relative_to(r).parts)"),
    (PATH_TEXT, "found.append(p.relative_to(r))"),
    (PATH_TEXT, "Path(p.relative_to(r)).as_posix()"),
    (PATH_TEXT, "os.path.join(a, p.relative_to(r))"),
    (PATH_TEXT, "rel = p.relative_to(r)\nname = rel.as_posix()"),
    (PATH_TEXT, "rel = p.relative_to(r)\nopen(root / rel, 'rb')"),
    (PATH_TEXT, "rel = p.relative_to(r).as_posix()\nprint(rel)"),
    (PATH_TEXT, "rel = p.relative_to(r)\nrel = 3\nother = str(other_name)"),
    (SEPARATOR, "'/'.join(names)"),
    (SEPARATOR, "', '.join(sorted(names))"),
    (SEPARATOR, "path / 'data' / name"),
    (SEPARATOR, "from os import fspath"),
    (PATH_TEXT, "os.path.join(a, *p.relative_to(r).parts)"),
    (PATH_TEXT, "str(p.relative_to(r).parts)"),
    (PATH_TEXT, "'/'.join(p.relative_to(r).parts)"),
    (PATH_TEXT, "log.info('%s', p.relative_to(r).parts)"),
    (PATH_TEXT, "'/'.join(p.relative_to(r).parts[:-1]) + p.name"),
    (ALIAS, "open(p, 'rb')"),
    (ALIAS, "io.open(p, 'rb')"),
    (ALIAS, "p.open('rb')"),
    (ALIAS, "from tempfile import NamedTemporaryFile"),
    (ALIAS, "from os import fdopen"),
    (ALIAS, "tempfile.NamedTemporaryFile()"),
    (ALIAS, "io.TextIOWrapper(raw, encoding='utf-8', newline='\\n')"),
    (ALIAS, "opened = True"),
    (ALIAS, "def open(self): pass"),
    (ALIAS, "self.open = 3"),
]


def flagged(check, line):
    tree = ast.parse(line)
    if check in (ENCODING, ENCODING_IN_A_TEST):
        return bool(encoding_faults(tree, tool=check == ENCODING))
    checks = {
        LINE_END: line_end_faults,
        PATH_TEXT: path_text_faults,
        ALIAS: alias_faults,
        SEPARATOR: separator_faults,
    }
    return bool(checks[check](tree))


@pytest.mark.parametrize(("check", "line"), FORBIDDEN, ids=lambda v: v)
def test_a_source_check_finds_what_it_forbids(check, line):
    assert flagged(check, line)


@pytest.mark.parametrize(("check", "line"), ALLOWED, ids=lambda v: v)
def test_a_source_check_leaves_alone_what_is_right(check, line):
    assert not flagged(check, line)


ONE_FAULT_EACH = {
    test_text_is_read_and_written_as_utf8_by_name: "p.write_text(s, encoding='cp950', newline='\\n')",
    test_the_tool_writes_its_text_files_with_unix_line_ends: "p.write_text(s, encoding='utf-8')",
    test_a_relative_path_becomes_text_with_forward_slashes: "name = str(p.relative_to(r))",
}


@pytest.mark.parametrize("test", list(ONE_FAULT_EACH), ids=lambda t: t.__name__)
def test_each_source_test_fails_on_its_own_fault_and_on_no_other(test, tmp_path):
    """The three tests above, run on a planted file of the tool: each must fail for the
    fault that is its own, and pass on the two that are not."""
    for owner, line in ONE_FAULT_EACH.items():
        planted = tmp_path / f"{owner.__name__}.py"
        planted.write_text(f"{line}\n", encoding="utf-8")
        if owner is test:
            with pytest.raises(AssertionError, match=f"{planted.name}:1"):
                test(planted)
        else:
            test(planted)
    aliased = tmp_path / "aliased.py"
    aliased.write_text("_write = open\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="aliased.py:1"):
        test_the_tool_writes_its_text_files_with_unix_line_ends(aliased)
    joined = tmp_path / "joined.py"
    joined.write_text("name = os.path.join('data', 'raw', digest)\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="joined.py:1"):
        test_a_relative_path_becomes_text_with_forward_slashes(joined)


def test_a_test_may_name_another_encoding_than_the_tool():
    tree = ast.parse("p.write_text(s, encoding='cp950')")
    assert encoding_faults(tree, tool=True) and not encoding_faults(tree, tool=False)
    assert encoding_faults(ast.parse("p.write_text(s)"), tool=False)


# ── line ends, where the source cannot show them ────────────────────────────

AS_TEXT_WITHOUT_NEWLINE = [
    "open(target, 'w', encoding='utf-8').close()",
    "MODE = 'w'\nopen(target, MODE, encoding='utf-8').close()",
    "open(target, mode='a', encoding='utf-8').close()",
    "open(target, 'w', encoding='utf-8', newline='').close()",
    "target.write_text('x', encoding='utf-8')",
    "target.open('a', encoding='utf-8').close()",
    "import io\nio.open(target, 'w', encoding='utf-8').close()",
    "import os\nfd = os.open(target, os.O_WRONLY | os.O_CREAT)\n"
    "try:\n    os.fdopen(fd, 'w', encoding='utf-8').close()\n"
    "except BaseException:\n    os.close(fd)\n    raise",
    "import logging\nlogging.FileHandler(target, encoding='utf-8').close()",
    "import tempfile\ntempfile.NamedTemporaryFile('w', encoding='utf-8', dir=target.parent).close()",
]
AS_THE_TOOL_MAY = [
    "open(target, 'w', encoding='utf-8', newline='\\n').close()",
    "target.write_text('x', encoding='utf-8', newline='\\n')",
    "open(target, 'wb').close()",
    "target.write_bytes(b'x')\nopen(target, encoding='utf-8').close()",
    "target.write_bytes(b'x')\ntarget.read_text(encoding='utf-8')",
    "import tempfile\ntempfile.NamedTemporaryFile(dir=target.parent).close()",
]


def run_as(file, source, tmp_path):
    """Run `source` as if it stood in `file` of the project."""
    target = tmp_path / "written.txt"
    exec(compile(source, str(ROOT / file), "exec"), {"target": target})
    return target


@pytest.mark.parametrize("source", AS_TEXT_WITHOUT_NEWLINE)
@pytest.mark.parametrize("file", ["avaloqdoc/planted.py", "scripts/planted.py"])
def test_the_tool_is_refused_a_text_file_without_unix_line_ends(file, source, tmp_path):
    before = len(conftest._crlf_writes)
    try:
        with pytest.raises(AssertionError, match="CR LF"):
            run_as(file, source, tmp_path)
        recorded = conftest._crlf_writes[before:]
        # recorded too: a refusal that the tool swallowed still makes the run a failed run
        (place,) = recorded  # inside the project, short enough to type from a screen
        assert re.fullmatch(r"(avaloqdoc|scripts)/planted\.py:\d+", place) and place.startswith(
            file
        )
    finally:
        del conftest._crlf_writes[before:]  # planted here, not a fault of the tool


@pytest.mark.parametrize("source", [*AS_THE_TOOL_MAY, *AS_TEXT_WITHOUT_NEWLINE])
def test_the_rule_for_line_ends_is_the_tools_alone(source, tmp_path):
    """A test may write its files as it likes; the tool may do what keeps the bytes."""
    before = len(conftest._crlf_writes)
    run_as("tests/planted.py", source, tmp_path)
    if source in AS_THE_TOOL_MAY:
        run_as("avaloqdoc/planted.py", source, tmp_path)
    assert len(conftest._crlf_writes) == before


def test_what_the_tool_writes_holds_no_carriage_return(cfg):
    """On Windows this is the proof itself; elsewhere the checks above stand in for it. The
    files are read as bytes: read as text, CR LF comes back as a plain line end there."""
    from test_search import DOCS

    from avaloqdoc import cli
    from avaloqdoc.llms import write_outputs
    from avaloqdoc.state import State

    write_outputs(DOCS, replace(cfg.output, write_full=True), name="N", description="D", when="x")
    state = State(pages={"https://docs.example/a.htm": {"raw_path": "data/raw/a.html"}})
    state.save(cfg.paths.state_file)
    cli._setup_logging(cfg, verbose=False)
    try:
        cli.log.info("a line in the log file\nand a second one")
    finally:
        cli._setup_logging(None, verbose=False)  # closes the log file
    written = [path for path in sorted(cfg.root.rglob("*")) if path.is_file()]
    kinds = {path.suffix for path in written}
    assert {".md", ".txt", ".json", ".log"} <= kinds, kinds
    assert [path for path in written if b"\r" in path.read_bytes()] == []


def test_the_log_file_is_opened_as_logging_would_open_it_but_for_the_line_end(tmp_path):
    from avaloqdoc import cli

    plain = cli._LogFile(tmp_path / "plain.log", encoding="utf-8")
    lenient = cli._LogFile(tmp_path / "lenient.log", encoding="utf-8", errors="backslashreplace")
    try:
        assert (plain.stream.encoding, plain.stream.errors) == ("utf-8", "strict")
        assert lenient.stream.errors == "backslashreplace" and lenient.stream.mode == "a"
    finally:
        plain.close()
        lenient.close()


def test_paths_as_text_on_a_windows_path():
    """The three places where the tool turns a path into text that is stored or shown, tried
    with Windows paths (`PureWindowsPath` works on every system)."""
    import hashlib
    from pathlib import PureWindowsPath
    from types import SimpleNamespace

    from avaloqdoc.cli import shown_from
    from avaloqdoc.crawl import raw_path_for
    from avaloqdoc.search import page_name

    root = PureWindowsPath("C:/Users/name/docs2kb")
    cfg = SimpleNamespace(root=root, paths=SimpleNamespace(raw_dir=root / "data" / "raw"))
    url = "https://docs.example/a.htm"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    assert raw_path_for(url, cfg) == f"data/raw/{digest}.html"

    page = root / "output" / "pages" / "abs" / "aml" / "x.md"
    assert page_name(page, root / "output") == "pages/abs/aml/x.md"

    assert shown_from(root, root / "output" / "pages") == "output/pages"
    assert shown_from(root, root / "data" / "raw" / "x.html") == "data/raw/x.html"
    outside = PureWindowsPath("D:/elsewhere/file.txt")
    assert shown_from(root, outside) == str(outside)  # not inside the project: as it is


# ── the machinery that decides which tests run (tests/conftest.py) ──────────


def test_a_link_asked_for_by_a_test_is_told_from_one_pytest_makes_itself():
    """`Path.symlink_to` reaches `os.symlink` from `pathlib` on Python 3.12 and from
    `pathlib._local` on 3.13 and later. If that frame were taken for the caller, pytest's own
    link for a temporary folder would count as a test's, and every test with a `tmp_path`
    would be skipped where links cannot be made."""
    from conftest import made_by

    assert made_by(["pathlib", "test_search", "_pytest.python"]) == "test_search"
    assert made_by(["pathlib._local", "pathlib._local", "test_llms"]) == "test_llms"
    assert made_by(["pathlib", "_pytest.pathlib", "_pytest.tmpdir"]) == "_pytest.pathlib"
    assert made_by(["pathlib._local", "_pytest.pathlib"]) == "_pytest.pathlib"
    assert made_by(["test_search_states"]) == "test_search_states"  # `os.symlink` called directly
    assert made_by(["pathlib"]) == ""


def test_a_reason_can_skip_no_more_tests_than_have_it(request):
    """The bounds of the check at the end of the run. For links: the tests that call
    `symlink_to` or `os.symlink`, counted in the source, with room for the parametrized
    ones. For the others: the tests that carry the condition."""
    makers = 0
    for path in TESTS:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        makers += sum(
            1 for node in calls(tree) if name_and_owner(node)[0] in ("symlink_to", "symlink")
        )
    assert 0 < makers <= conftest.MOST[conftest.NO_SYMLINK]
    carrying = {}
    for item in request.session.items:
        for reason in {mark.kwargs.get("reason") for mark in item.iter_markers("skipif")}:
            carrying[reason] = carrying.get(reason, 0) + 1
    # the tests that skip themselves when SQLite kept a build in memory: counted as tests,
    # one for each set of parameters, like the others
    needle = "pytest.skip(f" + '"{conftest.SQLITE_KEPT_IT_IN_MEMORY}'
    sources = {}
    for item in request.session.items:
        function = getattr(item, "function", None)
        if function not in sources:
            sources[function] = needle in inspect.getsource(function) if function else False
        if sources[function]:
            reason = conftest.SQLITE_KEPT_IT_IN_MEMORY
            carrying[reason] = carrying.get(reason, 0) + 1
    assert set(carrying) <= set(conftest.MOST), "a condition whose reason has no bound"
    for reason, number in carrying.items():
        assert number <= conftest.MOST[reason], reason
    option = request.config.option
    whole_suite = {item.path for item in request.session.items} >= {
        path for path in TESTS if path.name.startswith("test_")
    } and not (option.keyword or option.markexpr or option.deselect)
    if whole_suite:  # to the test: a condition put on one more test changes the number
        assert carrying == {
            reason: most for reason, most in conftest.MOST.items() if reason != conftest.NO_SYMLINK
        }
    assert max(conftest.MOST.values()) <= 100  # far below "every test with a tmp_path"


def outcome(call, *args):
    """What `call` raised, a skip included (a skip is not an `Exception`)."""
    try:
        call(*args)
    except BaseException as exc:
        return exc
    return None


def test_only_a_refused_privilege_becomes_a_skip():
    """Any other error of making a link is the test's business and must reach it; if it
    became a skip, a failing test would look like a skipped one. No link is made here, so
    this runs where links cannot be made, which is where it counts."""

    def refused_with(error):
        def system_call(src, dst):
            raise error

        return outcome(conftest.link_or_skip(system_call), "target", "link")

    exists = FileExistsError(17, "File exists")
    assert refused_with(exists) is exists
    denied = OSError("Access is denied")
    denied.winerror = 5
    assert refused_with(denied) is denied
    assert refused_with(PermissionError(13, "Permission denied")).__class__ is PermissionError

    skip = outcome(conftest.link_or_skip(conftest.refused_like_windows), "target", "link")
    assert isinstance(skip, pytest.skip.Exception) and conftest.NO_SYMLINK in str(skip)
    assert outcome(conftest.link_or_skip(lambda src, dst: None), "target", "link") is None


def test_a_refusal_skips_the_test_that_asked_and_not_pytest(monkeypatch, tmp_path):
    """Who asked is read from the calling frames. A test asks directly or through `pathlib`;
    so does pytest for its own link, and pytest must get the plain error."""
    refusing = conftest.link_or_skip(conftest.refused_like_windows)
    monkeypatch.setattr(os, "symlink", refusing)

    def asked_from(module, source):
        scope = {"__name__": module, "os": os, "Path": Path, "link": tmp_path / "link"}
        exec(f"def ask():\n    {source}\n", scope)
        return outcome(scope["ask"])

    for source in ("os.symlink('target', link)", "link.symlink_to('target')"):
        for module in ("test_search", "conftest", "__main__"):
            assert isinstance(asked_from(module, source), pytest.skip.Exception), (module, source)
        for module in ("_pytest.pathlib", "_pytest.tmpdir", "pytest"):
            refusal = asked_from(module, source)
            assert isinstance(refusal, OSError) and refusal.winerror == 1314, (module, source)

    # and with nothing between: this function is called by pytest and asks for itself
    try:
        refusing("target", tmp_path / "link")
    except pytest.skip.Exception:
        pass
    except OSError:
        pytest.fail("the frame of pytest that called this test was taken for the one that asked")


def test_the_switch_for_symbolic_links_is_in_effect_when_it_is_set(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("x", encoding="utf-8")
    result = outcome(os.symlink, target, tmp_path / "link")
    if conftest.switched(conftest.NO_SYMLINKS):
        assert isinstance(result, pytest.skip.Exception) and not (tmp_path / "link").is_symlink()
    elif sys.platform != "win32":
        assert result is None and (tmp_path / "link").is_symlink()


def test_the_rule_for_open_files_is_in_effect_where_it_holds(tmp_path):
    """Under the switch, and on Windows by itself: an open database cannot be deleted.
    (This test does not ask for `windows_file_rules`: the switch must have done it.)"""
    database = tmp_path / "index.sqlite"
    conn = sqlite3.connect(database)
    try:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()
        result = outcome(os.unlink, database)
    finally:
        conn.close()
    if sys.platform == "win32" or conftest.switched(conftest.WINDOWS_FILES):
        assert isinstance(result, PermissionError) and database.exists()
    else:
        assert result is None and not database.exists()


BOTH = {"AVALOQDOC_TEST_WINDOWS_FILES": "1", "AVALOQDOC_TEST_NO_SYMLINKS": "1", "HOME": "/x"}


def test_the_rules_of_windows_are_switched_on_together_or_not_at_all():
    """The command in CLAUDE.md turns on three rules. A run with only some of them looks
    like that run and is not."""
    wrong = conftest.wrong_with_the_switches
    assert wrong({"HOME": "/x"}, False, False) is None
    assert wrong(BOTH, True, True) is None
    for environ, warns, as_error, missing in [
        (BOTH, False, False, "python -X warn_default_encoding, python -W error::EncodingWarning"),
        (BOTH, True, False, "python -W error::EncodingWarning"),
        (BOTH, False, True, "python -X warn_default_encoding"),
        ({"AVALOQDOC_TEST_WINDOWS_FILES": "1"}, True, True, "AVALOQDOC_TEST_NO_SYMLINKS=1"),
        ({"AVALOQDOC_TEST_NO_SYMLINKS": "1"}, True, True, "AVALOQDOC_TEST_WINDOWS_FILES=1"),
    ]:
        message = wrong(environ, warns, as_error)
        assert message and "together or not at all" in message, (environ, warns, as_error)
        assert message.endswith(f"missing: {missing}"), message
    # the options of the interpreter without a switch: an ordinary run, only stricter
    for warns, as_error in [(True, False), (False, True), (True, True)]:
        assert wrong({"HOME": "/x", "PYTHONWARNDEFAULTENCODING": "1"}, warns, as_error) is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("AVALOQDOC_TEST_WINDOWS_FILE", "1"),
        ("AVALOQDOC_TEST_NO_SYMLINK", "1"),
        ("AVALOQDOC_TEST_WINDOWS_FILES", "true"),
        ("AVALOQDOC_TEST_NO_SYMLINKS", ""),
        ("AVALOQ_TEST_WINDOWS_FILES", "1"),
        ("AVALOQDOC_NO_SYMLINKS", "1"),
        ("AVALOQDOC_TEST_ENCODINGS", "1"),
    ],
)
def test_a_switch_that_is_misspelled_or_not_1_is_refused(name, value, monkeypatch):
    conftest.pytest_configure(None)  # the switches of this run are in order
    assert name in conftest.wrong_with_the_switches({name: value}, False, False)
    assert name in conftest.wrong_with_the_switches({**BOTH, name: value}, True, True)
    monkeypatch.setenv(name, value)
    with pytest.raises(pytest.UsageError, match=name):
        conftest.pytest_configure(None)


def a_real_skip(request, reason):
    """The report pytest itself makes of a test that calls `pytest.skip(reason)`."""
    call = pytest.CallInfo.from_call(lambda: pytest.skip(reason), when="call")
    return pytest.TestReport.from_item_and_call(request.node, call)


def test_every_skip_of_the_run_is_recorded_with_its_reason(request, monkeypatch):
    monkeypatch.setattr(conftest, "_skipped", [])
    monkeypatch.setattr(conftest, "_expected_failures", [])
    whole_file = pytest.CollectReport(
        "tests/test_x.py", "skipped", ("tests/test_x.py", 3, "Skipped: no such module"), []
    )
    conftest.pytest_collectreport(whole_file)
    conftest.pytest_collectreport(pytest.CollectReport("tests/test_y.py", "passed", None, []))
    assert conftest._skipped == [("tests/test_x.py", "no such module")]
    del conftest._skipped[:]
    conftest.pytest_runtest_logreport(a_real_skip(request, conftest.NO_SYMLINK))
    conftest.pytest_runtest_logreport(a_real_skip(request, "some other reason"))
    passed = pytest.TestReport.from_item_and_call(
        request.node, pytest.CallInfo.from_call(lambda: None, when="call")
    )
    conftest.pytest_runtest_logreport(passed)
    expected_failure = a_real_skip(request, "not a skip")
    expected_failure.wasxfail = "pytest marks a test that failed as expected like this"
    conftest.pytest_runtest_logreport(expected_failure)  # pytest counts it apart, as xfailed
    conftest.pytest_runtest_logreport(expected_failure)  # and reports setup, call, teardown
    assert conftest._skipped == [
        (request.node.nodeid, conftest.NO_SYMLINK),
        (request.node.nodeid, "some other reason"),
    ]
    assert conftest._expected_failures == [request.node.nodeid]


def test_a_skip_for_a_link_that_no_test_asked_for_and_an_expected_failure_are_faults(
    monkeypatch,
):
    """`pytest.skip(NO_SYMLINK)` written into a test, and `xfail`, would hide a test with a
    reason that looks right."""
    monkeypatch.setattr(conftest, "holds_here", lambda text: True)
    skipped = [("t1", conftest.NO_SYMLINK), ("t2", conftest.NO_SYMLINK), ("t3", "other")]
    faults = conftest.faults_of_the_run
    assert faults(skipped, [], refused_links=["t1", "t2", "t9"]) == []
    (fault,) = faults(skipped, [], refused_links=["t1"])
    assert "1 tests were skipped for symbolic links without having asked" in fault
    assert fault.endswith("The first: t2")
    (fault,) = faults([], [], expected_failures=["t4", "t5"])
    assert "2 tests are marked as expected to fail" in fault and fault.endswith("The first: t4")


def test_only_the_tests_that_kill_a_build_may_find_it_in_memory(monkeypatch):
    """That reason cannot be decided before the test has tried, so on Windows it holds for
    any test. It is the reason of three tests, by their names."""
    monkeypatch.setattr(conftest, "holds_here", lambda text: True)
    reason = f"{conftest.SQLITE_KEPT_IT_IN_MEMORY}: the kill left no journal"
    first, second = conftest.MAY_FIND_THE_BUILD_IN_MEMORY
    theirs = [
        (f"tests/test_search.py::{first}[False]", reason),
        (f"tests/test_search.py::{first}[True]", reason),
        (f"tests/test_search.py::{second}", reason),
    ]
    assert conftest.faults_of_the_run(theirs, []) == []
    (fault,) = conftest.faults_of_the_run(
        [*theirs[:1], ("tests/test_x.py::test_other", reason)], []
    )
    assert "1 tests were skipped as if they had killed a build" in fault
    assert fault.endswith("The first: tests/test_x.py::test_other")


SKIPS_WRITTEN_INTO_A_TEST = {
    ("conftest.py", "symlink"),  # the refused link
    ("test_search.py", conftest.MAY_FIND_THE_BUILD_IN_MEMORY[0]),
    ("test_search.py", conftest.MAY_FIND_THE_BUILD_IN_MEMORY[1]),
    ("test_portability.py", "a_real_skip"),  # the skip that the tests of the machinery make
}


def test_no_test_skips_itself_but_the_ones_known_for_it():
    """A condition on a test (`skipif`) is counted to the test in `MOST`. A skip written
    into a test (`pytest.skip(...)` under an `if`), an expected failure, a module that is
    skipped when something cannot be imported: on Windows they could hide a test with a
    reason that holds there, and here nothing would be seen. So they are known by place."""
    found, marks = set(), set()
    for path in TESTS:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            of_pytest = getattr(node.value, "id", "") == "pytest"
            called = isinstance(parents.get(node), ast.Call) and parents[node].func is node
            if of_pytest and called and node.attr in ("skip", "xfail", "importorskip"):
                inside = parents.get(node)
                while inside is not None and not isinstance(inside, ast.FunctionDef):
                    inside = parents.get(inside)
                found.add((path.name, inside.name if inside is not None else "<module>"))
            elif getattr(node.value, "attr", "") == "mark" and node.attr in ("skip", "xfail"):
                marks.add(f"{path.name}:{node.lineno}")
    assert marks == set()  # `skipif` with a reason of conftest.py is the only mark that skips
    assert found == SKIPS_WRITTEN_INTO_A_TEST


def test_how_the_options_of_the_interpreter_are_read():
    is_error = conftest.encoding_warning_is_an_error
    assert is_error([("error", None, EncodingWarning, None, 0)])
    assert is_error([("ignore", None, Warning, None, 0), ("error", None, EncodingWarning, None, 0)])
    assert not is_error([])
    assert not is_error([("error", None, DeprecationWarning, None, 0)])
    assert not is_error([("error", None, Warning, None, 0)])
    assert not is_error([("default", None, EncodingWarning, None, 0)])
    assert not is_error([("ignore", None, EncodingWarning, None, 0)])
    # and as the run itself was started: the two options are on together or both off
    assert is_error(warnings.filters) == bool(sys.flags.warn_default_encoding) or not (
        conftest.switched(conftest.WINDOWS_FILES) or conftest.switched(conftest.NO_SYMLINKS)
    )


def test_a_test_that_is_refused_a_link_is_noted_as_the_one_that_asked(monkeypatch):
    monkeypatch.setattr(conftest, "_refused_links", [])
    refusing = conftest.link_or_skip(conftest.refused_like_windows)
    assert isinstance(outcome(refusing, "target", "link"), pytest.skip.Exception)
    (asked,) = conftest._refused_links
    assert asked.endswith("::test_a_test_that_is_refused_a_link_is_noted_as_the_one_that_asked")
    assert asked == conftest.current_test()


@pytest.mark.parametrize("reason", list(conftest.MOST))
def test_a_run_that_skips_far_too_many_tests_for_one_reason_is_a_failed_run(reason, monkeypatch):
    monkeypatch.setattr(conftest, "holds_here", lambda text: True)  # only the number counts

    killer = f"tests/test_search.py::{conftest.MAY_FIND_THE_BUILD_IN_MEMORY[0]}"

    def faults(number):
        skipped = [(f"{killer}[{n}]", f"{reason}: and more words") for n in range(number)]
        skipped.append(("other", "another reason"))
        return conftest.faults_of_the_run(skipped, [])

    assert faults(conftest.MOST[reason]) == []
    (fault,) = faults(conftest.MOST[reason] + 1)
    assert f"{conftest.MOST[reason] + 1} tests were skipped" in fault and reason in fault


def test_a_skip_for_a_reason_that_does_not_hold_here_is_a_failed_run(monkeypatch):
    """A wrong condition on a skip (`skipif(True)`) hides its tests. On the development
    machine without the switches nothing is skipped, so there every skip is that."""
    monkeypatch.delenv(conftest.NO_SYMLINKS, raising=False)
    monkeypatch.delenv(conftest.WINDOWS_FILES, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    for reason in (
        conftest.NO_SYMLINK,
        conftest.OPEN_FILE_RULE,
        conftest.NEEDS_PERMISSIONS,
        conftest.NEEDS_POSIX,
        conftest.NO_BASH,
        "a reason nobody wrote down",
    ):
        assert not conftest.holds_here(reason), reason
        (fault,) = conftest.faults_of_the_run([("t", reason)], [])
        assert "does not hold on this machine" in fault and reason in fault
    assert not conftest.holds_here(f"{conftest.SQLITE_KEPT_IT_IN_MEMORY}: no journal left")

    monkeypatch.setenv(conftest.NO_SYMLINKS, "1")
    assert conftest.holds_here(conftest.NO_SYMLINK)
    assert not conftest.holds_here(conftest.OPEN_FILE_RULE)
    monkeypatch.setenv(conftest.WINDOWS_FILES, "1")
    assert conftest.holds_here(conftest.OPEN_FILE_RULE)
    assert not conftest.holds_here(conftest.NEEDS_PERMISSIONS)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    assert conftest.holds_here(conftest.NEEDS_PERMISSIONS)
    assert not conftest.holds_here(conftest.NEEDS_POSIX)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert conftest.holds_here(conftest.NO_BASH)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv(conftest.NO_SYMLINKS)
    monkeypatch.delenv(conftest.WINDOWS_FILES)
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    for reason in (
        conftest.NO_SYMLINK,
        conftest.OPEN_FILE_RULE,
        conftest.NEEDS_PERMISSIONS,
        conftest.NEEDS_POSIX,
        f"{conftest.SQLITE_KEPT_IT_IN_MEMORY}: the kill left no journal",
    ):
        assert conftest.holds_here(reason), reason


def test_the_other_faults_of_a_run_and_how_the_run_ends(monkeypatch, capsys):
    from types import SimpleNamespace

    assert conftest.faults_of_the_run([], [], counted_by_pytest=0) == []
    (fault,) = conftest.faults_of_the_run([], [], counted_by_pytest=3)
    assert "its record of the skips is broken" in fault
    (fault,) = conftest.faults_of_the_run([], ["avaloqdoc/llms.py:1", "avaloqdoc/cli.py:2"])
    assert "2 times" in fault and "avaloqdoc/llms.py:1" in fault

    def finish(skipped, crlf_writes, reporter, status=pytest.ExitCode.OK):
        monkeypatch.setattr(conftest, "_skipped", skipped)
        monkeypatch.setattr(conftest, "_crlf_writes", crlf_writes)
        monkeypatch.setattr(conftest, "_faults", [])
        monkeypatch.setattr(conftest, "_refused_links", [])
        monkeypatch.setattr(conftest, "_expected_failures", [])
        plugins = SimpleNamespace(get_plugin=lambda name: reporter)
        session = SimpleNamespace(config=SimpleNamespace(pluginmanager=plugins), exitstatus=status)
        conftest.pytest_sessionfinish(session, status)
        if reporter is not None:
            conftest.pytest_terminal_summary(reporter)
        return session.exitstatus

    lines = []
    reporter = SimpleNamespace(
        stats={"skipped": []},
        write_line=lambda text, **style: lines.append(text),
    )
    assert finish([], [], None) == 0 and finish([], [], reporter) == 0
    assert not [line for line in lines if line.startswith("ERROR")]
    assert finish([], ["avaloqdoc/llms.py:1"], None) == pytest.ExitCode.TESTS_FAILED
    assert conftest.FAULTS_IN_THE_LAST_LINE not in reporter.stats
    assert finish([], ["avaloqdoc/llms.py:1"], reporter) == pytest.ExitCode.TESTS_FAILED
    assert len(reporter.stats.pop(conftest.FAULTS_IN_THE_LAST_LINE)) == 1
    (line,) = [line for line in lines if not line.startswith("Rules of Windows in this run")]
    assert line.startswith("ERROR tests/conftest.py - the tool opened a text file")
    assert finish([("t", "a reason nobody wrote down")], [], None) == pytest.ExitCode.TESTS_FAILED
    reporter.stats["skipped"] = ["one", "two"]
    assert finish([], [], reporter) == pytest.ExitCode.TESTS_FAILED
    # a run that failed or was interrupted keeps its own exit status
    for status in (pytest.ExitCode.TESTS_FAILED, pytest.ExitCode.INTERRUPTED):
        assert finish([], ["avaloqdoc/llms.py:1"], reporter, status) == status
    # without pytest's reporter (`-p no:terminal`) the reason still goes somewhere
    capsys.readouterr()
    finish([], ["avaloqdoc/llms.py:1"], None)
    assert capsys.readouterr().err.startswith("ERROR tests/conftest.py - the tool opened")


def run_planted(tmp_path, test_source, tool_source=None, options=(), switches=()):
    """A run of pytest of its own, with this conftest.py, one planted test file and, if
    given, one planted module of the tool (`scripts/planted_tool.py`). The child gets the
    rules of Windows that `options` (of the interpreter) and `switches` name, and no other."""
    import subprocess

    tests = tmp_path / "project" / "tests"
    tests.mkdir(parents=True)
    shutil.copy(ROOT / "tests" / "conftest.py", tests / "conftest.py")
    (tests / "test_planted.py").write_text(test_source, encoding="utf-8")
    if tool_source is not None:
        (tests.parent / "scripts").mkdir()
        (tests.parent / "scripts" / "planted_tool.py").write_text(tool_source, encoding="utf-8")
    # without the switches of this run: the child does not get the interpreter's options
    rules = ("AVALOQDOC_TEST", "PYTHONWARNDEFAULTENCODING", "PYTHONWARNINGS")
    env = {
        name: value for name, value in os.environ.items() if not any(rule in name for rule in rules)
    }
    env["PYTHONPATH"] = str(ROOT)
    env.update(dict.fromkeys(switches, "1"))
    run = subprocess.run(
        [sys.executable, *options, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=tests.parent,
        env=env,
        capture_output=True,
        timeout=120,  # a child that hangs must not hang the suite
    )
    return run.returncode, (run.stdout + run.stderr).decode("utf-8", "replace").splitlines()


WRONG_SKIP = """import pytest


def test_passes():
    pass


@pytest.mark.skipif(True, reason="a condition that is always true")
def test_hidden():
    raise AssertionError("never run")
"""


def test_a_fault_of_the_run_is_a_line_of_its_own_that_names_the_reason(tmp_path):
    """As pytest prints it, read back from a real run: the line must start at the margin and
    look like pytest's line for a file it could not load, because `scripts/setup.sh` shows
    and counts exactly those lines (`test_setup_script.py`)."""
    code, lines = run_planted(tmp_path, WRONG_SKIP)
    assert code == pytest.ExitCode.TESTS_FAILED, lines
    (fault,) = [line for line in lines if line.startswith("ERROR tests/")]
    assert fault.startswith(
        "ERROR tests/conftest.py - 1 tests were skipped for a reason that does not hold"
    )
    assert fault.endswith(
        'or is not known: "a condition that is always true". '
        "The first: tests/test_planted.py::test_hidden"
    )
    assert "Skipped, by reason: 1 other" in lines
    # and the last line does not read as a clean run
    assert lines[-1].startswith("1 passed, 1 skipped, 1 faults of the run (the ERROR lines"), lines


EXPECTED_TO_FAIL = """import pytest


@pytest.mark.xfail
def test_marked():
    raise AssertionError("a failure nobody would see")
"""

KEPT_OPEN = """_write = open  # kept when this module is loaded


def save(path):
    with _write(path, "w", encoding="utf-8") as fh:
        fh.write("a line\\n")
"""

USES_THE_KEPT_OPEN = """import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import planted_tool  # loaded while pytest reads this file, before any fixture runs


def test_saves(tmp_path):
    planted_tool.save(tmp_path / "saved.txt")
"""


def test_an_expected_failure_is_a_fault_of_the_run(tmp_path):
    code, lines = run_planted(tmp_path, EXPECTED_TO_FAIL)
    assert code == pytest.ExitCode.TESTS_FAILED, lines
    (fault,) = [line for line in lines if line.startswith("ERROR tests/")]
    assert "1 tests are marked as expected to fail" in fault and "::test_marked" in fault


def test_an_open_that_the_tool_kept_when_it_was_loaded_is_refused_too(tmp_path):
    """The refusal is in place before the first module of the tool is loaded: a session
    fixture would come after the test files, and what they import, have been read."""
    code, lines = run_planted(tmp_path, USES_THE_KEPT_OPEN, KEPT_OPEN)
    assert code == pytest.ExitCode.TESTS_FAILED, lines
    assert any(
        "scripts/planted_tool.py:5 opens a text file for writing without" in line for line in lines
    )
    (fault,) = [line for line in lines if line.startswith("ERROR tests/conftest.py - ")]
    assert fault.endswith("The first: scripts/planted_tool.py:5")
    assert any(line.startswith("ERROR tests/conftest.py - the tool opened") for line in lines)


def test_a_refused_write_in_a_tool_folder_outside_the_project_is_named_by_its_path(
    tmp_path, monkeypatch
):
    """A tool folder can be a link to somewhere else. The refusal must still be the refusal,
    with the place as it is, not an error about the place."""
    elsewhere = tmp_path / "elsewhere" / "avaloqdoc"
    elsewhere.mkdir(parents=True)
    folder = os.path.normcase(os.path.realpath(elsewhere)) + os.sep
    monkeypatch.setattr(conftest, "_TOOL", (*conftest._TOOL, folder))
    # (named as Python was given it, which need not be the shortest way to write the path)
    planted = elsewhere / ".." / "avaloqdoc" / "planted.py"
    code = compile("open(target, 'w', encoding='utf-8').close()", str(planted), "exec")
    before = len(conftest._crlf_writes)
    try:
        with pytest.raises(AssertionError, match="CR LF") as refusal:
            exec(code, {"target": tmp_path / "written.txt"})
        (place,) = conftest._crlf_writes[before:]
        assert place == f"{planted.as_posix()}:1" and place in str(refusal.value)
    finally:
        del conftest._crlf_writes[before:]


def test_installed_packages_are_not_taken_for_the_standard_library():
    """Without a venv they lie in a folder of the standard library. A package that opens a
    file is then the caller that counts, and it is not the tool."""
    library = os.sep.join(["", "usr", "lib", "python3.12"])

    def inside(*parts):
        return conftest.in_the_standard_library(os.sep.join([library, *parts]), library)

    assert inside("pathlib.py") and inside("logging", "__init__.py")
    assert not inside("site-packages", "yaml", "__init__.py")
    assert not inside("dist-packages", "yaml", "__init__.py")
    assert not conftest.in_the_standard_library(os.sep.join(["", "home", "x.py"]), library)
    assert not conftest.in_the_standard_library(library + "-other" + os.sep + "x.py", library)
    here = os.path.normcase(os.path.realpath(__file__))
    assert not conftest.in_the_standard_library(here)
    assert conftest.in_the_standard_library(os.path.normcase(os.path.realpath(ast.__file__)))
    assert not conftest.in_the_standard_library(os.path.normcase(os.path.realpath(pytest.__file__)))


def test_the_refusal_is_in_place_before_the_tool_is_loaded(monkeypatch):
    import builtins
    import io

    assert builtins.open is conftest.CHECKED_OPEN and io.open is conftest.CHECKED_OPEN
    assert "avaloqdoc.config" in sys.modules
    with pytest.raises(RuntimeError, match="too late, the tool is loaded"):
        conftest.refuse_the_tool_text_files_without_unix_line_ends()
    assert builtins.open is conftest.CHECKED_OPEN  # and nothing was wrapped a second time


def test_a_run_without_faults_prints_no_such_line(tmp_path):
    code, lines = run_planted(tmp_path, "def test_passes():\n    pass\n")
    assert code == 0 and not [line for line in lines if line.startswith("ERROR")], lines


ALL_SWITCHES = (conftest.WINDOWS_FILES, conftest.NO_SYMLINKS)
ALL_OPTIONS = ("-X", "warn_default_encoding", "-W", "error::EncodingWarning")
PASSES = "def test_passes():\n    pass\n"


@pytest.mark.parametrize(
    ("options", "switches", "missing"),
    [
        (ALL_OPTIONS[:2], ALL_SWITCHES, "python -W error::EncodingWarning"),
        (ALL_OPTIONS[2:], ALL_SWITCHES, "python -X warn_default_encoding"),
        ((*ALL_OPTIONS[:2], "-W", "error::DeprecationWarning"), ALL_SWITCHES, "python -W error::"),
        (ALL_OPTIONS, ALL_SWITCHES[:1], "AVALOQDOC_TEST_NO_SYMLINKS=1"),
        ((), ALL_SWITCHES[1:], "AVALOQDOC_TEST_WINDOWS_FILES=1"),
    ],
    ids=["no -W", "no -X", "another -W", "one switch", "the other switch"],
)
def test_a_run_with_some_of_the_rules_of_windows_does_not_start(
    tmp_path, options, switches, missing
):
    """As the run reads them itself: the switches from the environment, the options from
    the interpreter it was started with."""
    code, lines = run_planted(tmp_path, PASSES, options=options, switches=switches)
    assert code == pytest.ExitCode.USAGE_ERROR, lines
    (refusal,) = [line for line in lines if "together or not at all" in line]
    assert missing in refusal


def test_a_run_with_all_the_rules_of_windows_starts_and_says_so(tmp_path):
    code, lines = run_planted(tmp_path, PASSES, options=ALL_OPTIONS, switches=ALL_SWITCHES)
    assert code == 0, lines
    assert any(line.startswith("Rules of Windows in this run: an open file") for line in lines)
    code, lines = run_planted(tmp_path / "plain", PASSES)
    assert code == 0 and not any("Rules of Windows" in line for line in lines), lines
    assert not any(line.startswith("Skipped") for line in lines)


MAKES_A_LINK = """def test_links(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path / "target")
    raise AssertionError("not reached where links cannot be made")


def test_passes():
    pass
"""


def test_a_run_says_in_one_line_which_tests_were_skipped_by_reason(tmp_path):
    """As pytest prints it, where links cannot be made (here: by the switches)."""
    code, lines = run_planted(tmp_path, MAKES_A_LINK, options=ALL_OPTIONS, switches=ALL_SWITCHES)
    assert code == 0, lines
    assert "Skipped, by reason: 1 no symbolic links" in lines
    assert lines[-1].startswith("1 passed, 1 skipped in ")


def test_the_skips_of_a_run_by_reason_in_one_line():
    by_reason = conftest.skips_by_reason
    skipped = (
        [(f"p{n}", conftest.NEEDS_PERMISSIONS) for n in range(72)]
        + [(f"l{n}", conftest.NO_SYMLINK) for n in range(38)]
        + [(f"s{n}", conftest.NEEDS_POSIX) for n in range(29)]
        + [(f"o{n}", conftest.OPEN_FILE_RULE) for n in range(5)]
    )
    assert by_reason(skipped) == (
        "72 file permissions, 38 no symbolic links, 29 POSIX stand-in, 5 open files"
    )
    more = [("k", f"{conftest.SQLITE_KEPT_IT_IN_MEMORY}: no journal"), ("b", conftest.NO_BASH)]
    assert by_reason(more + [("x", "something else")] * 3) == (
        "3 other, 1 no bash, 1 build kept in memory"
    )
    assert set(conftest.IN_SHORT) == set(conftest.MOST)  # every reason has its short name


def test_the_file_of_a_connection_by_uri_is_a_path_of_the_system(tmp_path):
    """The tool opens its index by URI. On Windows the path in it starts with `/C:/`; taken
    as it is, the imitation of open files would not know the index when it is deleted."""
    import nturl2path

    index = tmp_path / "with blank" / "index.sqlite"
    assert conftest.database_file(index, None) == str(index)
    assert conftest.database_file(str(index), False) == str(index)
    assert conftest.database_file(f"{index.absolute().as_uri()}?mode=ro", True) == str(index)
    assert conftest.database_file(":memory:", None) == ":memory:"
    on_windows = conftest.database_file(
        "file:///C:/Users/name/my%20docs/index.sqlite?mode=rw", True, nturl2path.url2pathname
    )
    assert on_windows == "C:\\Users\\name\\my docs\\index.sqlite"


def busy():
    return pytest.raises(PermissionError, match="being used by another process")


def test_the_imitation_of_windows_refuses_to_delete_a_folder_with_an_open_database(
    tmp_path, windows_file_rules
):
    """`shutil.rmtree` deletes file by file through paths on Windows; the imitation must see
    it too, or a test that removes a folder over an open index passes here and fails there
    (42 tests did, found by the review of 2026-10-02)."""
    folder = tmp_path / "copy"
    folder.mkdir()
    conn = sqlite3.connect(folder / "index.sqlite")
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    with busy():
        shutil.rmtree(folder)
    assert (folder / "index.sqlite").exists()
    conn.close()
    shutil.rmtree(folder)
    assert not folder.exists()


def test_the_imitation_of_windows_refuses_every_way_to_delete_or_replace_an_open_database(
    tmp_path, windows_file_rules
):
    database = tmp_path / "index.sqlite"
    elsewhere = tmp_path / "moved.sqlite"
    other = tmp_path / "other.bin"
    other.write_bytes(b"other")
    conn = sqlite3.connect(database, isolation_level=None)
    conn.execute("CREATE TABLE t (x)")
    with busy():
        os.remove(database)
    with busy():
        os.unlink(database)
    with busy():
        database.unlink()
    with busy():
        os.rename(database, elsewhere)
    with busy():
        os.replace(database, elsewhere)
    with busy():
        database.replace(elsewhere)
    with busy():
        os.replace(other, database)  # the open file is where the other one is to go
    with busy():
        os.rename(other, database)
    assert database.exists() and other.read_bytes() == b"other" and not elsewhere.exists()

    # its journal: open as long as the transaction is, and no longer
    journal = tmp_path / "index.sqlite-journal"
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO t VALUES (1)")
    assert journal.exists()
    with busy():
        journal.unlink()
    conn.execute("ROLLBACK")
    journal.write_bytes(b"a stray file of that name")
    journal.unlink()
    conn.close()
    os.replace(other, elsewhere)  # nothing is open any more
    os.replace(elsewhere, database)
    assert database.read_bytes() == b"other"
    os.remove(database)


def test_the_imitation_of_windows_keeps_the_files_of_a_write_ahead_log_while_it_is_open(
    tmp_path, windows_file_rules
):
    database = tmp_path / "index.sqlite"
    conn = sqlite3.connect(database, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (x)")
    for suffix in ("-wal", "-shm"):
        side = tmp_path / f"index.sqlite{suffix}"
        assert side.exists()
        with busy():
            side.unlink()
        with busy():
            os.remove(side)
    conn.close()
    assert not (tmp_path / "index.sqlite-wal").exists()  # SQLite took them with it
    database.unlink()
