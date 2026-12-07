import builtins
import io
import os
import shutil
import sys
import sysconfig
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

ROOT = Path(__file__).resolve().parent.parent
_crlf_writes = []  # where the tool opened a text file that Windows would give CR LF

# ── line ends: what the tool writes must not depend on the system ───────────────────────

_STANDARD_LIBRARY = os.path.normcase(os.path.realpath(sysconfig.get_paths()["stdlib"]))
_TOOL = tuple(
    os.path.normcase(os.path.realpath(ROOT / folder)) + os.sep
    for folder in ("avaloqdoc", "scripts")
)


def writes_text(mode):
    return "b" not in mode and bool(set(mode) & set("wxa+"))


def asked_by_the_tool(frame):
    """`file:line` if the nearest caller outside the standard library is the tool's code
    (`pathlib`, `os`, `logging` and `tempfile` open files on behalf of their caller)."""
    while frame is not None:
        name = frame.f_code.co_filename
        if not name.startswith("<frozen"):
            real = os.path.normcase(os.path.realpath(name))
            if not in_the_standard_library(real):
                if not real.startswith(_TOOL):
                    return None
                try:  # inside the project: short, and without the user's folders
                    shown = Path(os.path.realpath(name)).relative_to(os.path.realpath(ROOT))
                except ValueError:  # the tool's folder is a link to somewhere else
                    shown = Path(name)
                return f"{shown.as_posix()}:{frame.f_lineno}"
        frame = frame.f_back
    return None


def in_the_standard_library(real, standard_library=_STANDARD_LIBRARY):
    """Where there is no venv, the packages that were installed lie in a folder of the
    standard library (`site-packages`); they are not part of it."""
    inside = real.startswith(standard_library + os.sep)
    return inside and not {"site-packages", "dist-packages"} & set(real.split(os.sep))


def unix_line_ends_checked(real_open):
    """`open` that refuses the tool a text file for writing without `newline="\n"`.

    On Windows such a file gets CR LF line ends. No test can see that here, and none there
    either as long as it reads the file back as text. The source check in
    `test_portability.py` cannot see a mode kept in a variable; this sees every call that a
    test reaches."""

    def checked(file, mode="r", *args, **kwargs):
        newline = args[3] if len(args) > 3 else kwargs.get("newline")
        if isinstance(mode, str) and writes_text(mode) and newline != "\n":
            where = asked_by_the_tool(sys._getframe(1))
            if where is not None:
                _crlf_writes.append(where)
                raise AssertionError(
                    f'{where} opens a text file for writing without newline="\\n": on '
                    "Windows its lines would end with CR LF"
                )
        return real_open(file, mode, *args, **kwargs)

    return checked


def refuse_the_tool_text_files_without_unix_line_ends():
    """Before the tool is imported: a module of the tool that keeps `open` under a name of
    its own (`_write = open`) keeps what it found when it was loaded."""
    loaded = [name for name in sys.modules if name.split(".")[0] == "avaloqdoc"]
    if loaded:
        raise RuntimeError(f"too late, the tool is loaded and may have kept `open`: {loaded}")
    checked = unix_line_ends_checked(builtins.open)
    builtins.open = checked
    io.open = checked  # `Path.open`, `os.fdopen`, `tempfile`
    return checked


CHECKED_OPEN = refuse_the_tool_text_files_without_unix_line_ends()

from avaloqdoc.config import load_config  # noqa: E402  (after the line above, on purpose)


@pytest.fixture
def cfg(tmp_path):
    """Real repo config, but with data/output redirected into tmp."""
    return load_config(ROOT / "config" / "avaloq.yaml", root=tmp_path)


@pytest.fixture
def no_real_sleep(monkeypatch):
    """Refuses real waiting. A crawler's `_sleep` is `time.sleep` unless a test replaces it,
    and the session check sleeps through `avaloqdoc.auth._sleep`. A test that reaches a pause
    it did not expect (a back-off, the pause before a re-login, the jitter of the shipped
    config, a second poll) fails at once instead of passing after it slept for real.
    A module turns this on for all its tests with an autouse fixture that asks for it."""
    import time

    def refuse(seconds):
        assert seconds == 0, f"this test would really sleep {seconds} s"

    monkeypatch.setattr(time, "sleep", refuse)
    monkeypatch.setattr("avaloqdoc.auth._sleep", refuse)


# ── the switches that bring rules of Windows to the development machine ────────────────

WINDOWS_FILES = "AVALOQDOC_TEST_WINDOWS_FILES"
NO_SYMLINKS = "AVALOQDOC_TEST_NO_SYMLINKS"


def switched(name):
    return os.environ.get(name) == "1"


def wrong_with_the_switches(environ, warns_missing_encoding, that_warning_is_an_error):
    """What is wrong with the way the rules of Windows are switched on, or None.

    A switch that is misspelled or set to something other than 1 would leave its rule off
    and the run green. So would a run with only some of the rules: it looks like the run of
    the command in CLAUDE.md and is not."""
    for name, value in sorted(environ.items()):
        meant = any(part in name for part in ("AVALOQDOC_TEST", "WINDOWS_FILES", "NO_SYMLINKS"))
        if meant and (name not in (WINDOWS_FILES, NO_SYMLINKS) or value != "1"):
            return f"{name}={value}: the switches are {WINDOWS_FILES}=1 and {NO_SYMLINKS}=1"
    on = {
        f"{WINDOWS_FILES}=1": environ.get(WINDOWS_FILES) == "1",
        f"{NO_SYMLINKS}=1": environ.get(NO_SYMLINKS) == "1",
        "python -X warn_default_encoding": bool(warns_missing_encoding),
        "python -W error::EncodingWarning": bool(that_warning_is_an_error),
    }
    switched_on = environ.get(WINDOWS_FILES) == "1" or environ.get(NO_SYMLINKS) == "1"
    # (the options of the interpreter alone are an ordinary run that is stricter: a
    # developer's shell may set PYTHONWARNDEFAULTENCODING)
    if switched_on and not all(on.values()):
        missing = ", ".join(name for name, is_on in on.items() if not is_on)
        return f"the rules of Windows are switched on together or not at all; missing: {missing}"
    return None


def encoding_warning_is_an_error(filters):
    """True if `-W error::EncodingWarning` is among the warning filters of the interpreter."""
    return any(
        action == "error" and category is EncodingWarning
        for action, _message, category, _module, _line in filters
    )


def pytest_configure(config):
    import warnings

    as_error = encoding_warning_is_an_error(warnings.filters)
    wrong = wrong_with_the_switches(os.environ, sys.flags.warn_default_encoding, as_error)
    if wrong:
        raise pytest.UsageError(wrong)


def pytest_terminal_summary(terminalreporter):
    for line in _faults:
        terminalreporter.write_line(line, red=True)
    rules = [
        text
        for on, text in (
            (switched(WINDOWS_FILES), "an open file cannot be deleted"),
            (switched(NO_SYMLINKS), "no symbolic links"),
            (sys.flags.warn_default_encoding, "a missing encoding is a warning"),
        )
        if on
    ]
    if rules:
        terminalreporter.write_line("Rules of Windows in this run: " + "; ".join(rules))
    if _skipped:
        # `scripts/setup.sh` puts this line into its report: the total alone does not say
        # whether the right tests were skipped on a machine far away
        terminalreporter.write_line("Skipped, by reason: " + skips_by_reason(_skipped))


# ── the reasons a test may be skipped for, and where each of them holds ─────────────────

NO_SYMLINK = "this account may not create symbolic links"
OPEN_FILE_RULE = "an open file cannot be deleted or replaced on Windows"
NEEDS_PERMISSIONS = "needs a user for whom file permissions count (not root, not Windows)"
NEEDS_POSIX = "the stand-in needs POSIX"
NO_BASH = "no bash on this machine"
SQLITE_KEPT_IT_IN_MEMORY = "this SQLite kept the whole build in memory"
# The most tests each reason can skip. For a reason that is a condition on the test
# (`skipif`), it is the number of tests that carry the condition, to the test: a condition
# put on one more test, or on a whole file, changes the number and is seen on every machine
# (`test_a_reason_can_skip_no_more_tests_than_have_it`). For links it is a bound with room
# (38 on 2026-10-02); which tests may be skipped for a link is decided by `_refused_links`.
# For the SQLite that kept a build in memory it is the number of tests that can say so: two
# test functions, one of them with two sets of parameters.
MAY_FIND_THE_BUILD_IN_MEMORY = (
    "test_a_killed_first_build_leaves_a_file_the_next_build_accepts",
    "test_search_recovers_the_last_complete_index_after_a_killed_build",
)
MOST = {
    NO_SYMLINK: 60,
    OPEN_FILE_RULE: 5,
    NEEDS_PERMISSIONS: 72,
    NEEDS_POSIX: 31,
    NO_BASH: 31,
    SQLITE_KEPT_IT_IN_MEMORY: 3,
}


IN_SHORT = {
    NO_SYMLINK: "no symbolic links",
    OPEN_FILE_RULE: "open files",
    NEEDS_PERMISSIONS: "file permissions",
    NEEDS_POSIX: "POSIX stand-in",
    NO_BASH: "no bash",
    SQLITE_KEPT_IT_IN_MEMORY: "build kept in memory",
}


def skips_by_reason(skipped):
    """`72 file permissions, 38 no symbolic links, ...`: short enough to copy by hand."""
    counted = {
        label: sum(1 for _test, reason in skipped if text in reason)
        for text, label in IN_SHORT.items()
    }
    counted["other"] = len(skipped) - sum(counted.values())
    by_number = sorted(counted.items(), key=lambda item: -item[1])
    return ", ".join(f"{number} {label}" for label, number in by_number if number)


def holds_here(reason):
    """True if `reason` is one of the reasons above and is true of this machine and run."""
    windows = sys.platform == "win32"
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    known = {
        NO_SYMLINK: windows or switched(NO_SYMLINKS),
        OPEN_FILE_RULE: windows or switched(WINDOWS_FILES),
        NEEDS_PERMISSIONS: windows or root,
        NEEDS_POSIX: windows,
        NO_BASH: shutil.which("bash") is None,
        # known only once the test has tried; the SQLite of the development machine does not
        SQLITE_KEPT_IT_IN_MEMORY: windows,
    }
    return any(holds for text, holds in known.items() if text in reason)


def made_by(module_names):
    """Who asked for a symbolic link: the first caller that is not `pathlib` itself.

    `module_names` are the modules of the calling frames, nearest first. `Path.symlink_to`
    calls `os.symlink` from a module named `pathlib` (Python 3.12) or `pathlib._local`
    (3.13 and later), so every `pathlib...` frame is passed over."""
    for name in module_names:
        if name != "pathlib" and not name.startswith("pathlib."):
            return name
    return ""


def refused_like_windows(src, dst, *args, **kwargs):
    exc = OSError("A required privilege is not held by the client")
    exc.winerror = 1314
    raise exc


def current_test():
    """The test that is running, as pytest names it in the environment."""
    return os.environ.get("PYTEST_CURRENT_TEST", "").rsplit(" (", 1)[0]


def link_or_skip(system_call):
    """`os.symlink` as the tests get it: a refusal for the missing privilege skips the test
    that asked, every other error and every refusal pytest itself meets is passed on."""

    def symlink(src, dst, *args, **kwargs):
        try:
            return system_call(src, dst, *args, **kwargs)
        except OSError as exc:
            names = []
            frame = sys._getframe(1)
            while frame is not None and len(names) < 8:
                names.append(frame.f_globals.get("__name__", ""))
                frame = frame.f_back
            caller = made_by(names)
            from_pytest = caller.startswith(("_pytest", "pytest"))
            if getattr(exc, "winerror", None) == 1314 and not from_pytest:
                _refused_links.append(current_test())
                pytest.skip(NO_SYMLINK)
            raise

    return symlink


@pytest.fixture(autouse=True)
def symbolic_links_or_skip(monkeypatch):
    """On Windows an ordinary account may not create a symbolic link (WinError 1314, "A
    required privilege is not held by the client"). A test that makes one is skipped there
    with that reason, at the moment it tries, instead of failing. On every other error, and
    wherever links can be made, the test runs as written.

    Only a link made by a test counts. pytest makes one of its own for every temporary
    folder (`pytest-current`) and puts up with a refusal; if that refusal became a skip, every
    test with a `tmp_path` would be skipped. So a call that comes from pytest gets the plain
    error.

    `AVALOQDOC_TEST_NO_SYMLINKS=1` makes the system call itself fail in that way, to try
    this on a machine that can make links: everything above it runs as it would on Windows."""
    system_call = refused_like_windows if switched(NO_SYMLINKS) else os.symlink
    monkeypatch.setattr(os, "symlink", link_or_skip(system_call))


_skipped = []  # (test, reason) of every test of this run that was skipped
_refused_links = []  # the tests that asked for a link and were refused the privilege
_expected_failures = []  # the tests marked `xfail` that ran
FAULTS_IN_THE_LAST_LINE = "faults of the run (the ERROR lines above)"
_faults = []  # the lines that say why a run without a failed test is a failed run


def skip_reason(report):
    longrepr = report.longrepr
    text = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
    return text.removeprefix("Skipped: ")


def pytest_runtest_logreport(report):
    if hasattr(report, "wasxfail"):
        if report.nodeid not in _expected_failures:
            _expected_failures.append(report.nodeid)
    elif report.skipped:
        _skipped.append((report.nodeid, skip_reason(report)))


def pytest_collectreport(report):
    if report.skipped:  # a whole file skipped while it was read (`importorskip`)
        _skipped.append((report.nodeid, skip_reason(report)))


def faults_of_the_run(
    skipped, crlf_writes, counted_by_pytest=None, refused_links=None, expected_failures=()
):
    """What makes a run a failed run although no test failed.

    A skip must not be able to hide the suite. If a reason skipped far more tests than can
    have it, its condition has gone wrong (the first version of the skip for symbolic links
    took every test with a temporary folder). A test skipped for a reason that is not true of
    this machine has a wrong condition: on macOS without the switches nothing is skipped."""
    faults = []
    for text, most in MOST.items():
        number = sum(1 for _test, reason in skipped if text in reason)
        if number > most:
            faults.append(
                f'{number} tests were skipped with the reason "{text}"; at most {most} '
                "can have it. A skip is hiding tests."
            )
    wrong = [(test, reason) for test, reason in skipped if not holds_here(reason)]
    if wrong:
        faults.append(
            f"{len(wrong)} tests were skipped for a reason that does not hold on this "
            f'machine or is not known: "{wrong[0][1]}". The first: {wrong[0][0]}'
        )
    elsewhere = [
        (test, reason)
        for test, reason in skipped
        if SQLITE_KEPT_IT_IN_MEMORY in reason
        and test.split("::")[-1].split("[")[0] not in MAY_FIND_THE_BUILD_IN_MEMORY
    ]
    if elsewhere:
        faults.append(
            f"{len(elsewhere)} tests were skipped as if they had killed a build. The first: "
            f"{elsewhere[0][0]}"
        )
    if refused_links is not None:
        unasked = [
            test for test, reason in skipped if NO_SYMLINK in reason and test not in refused_links
        ]
        if unasked:
            faults.append(
                f"{len(unasked)} tests were skipped for symbolic links without having asked "
                f"for one. The first: {unasked[0]}"
            )
    if expected_failures:
        faults.append(
            f"{len(expected_failures)} tests are marked as expected to fail (`xfail`); this "
            f"suite has none, a failure is a failure. The first: {expected_failures[0]}"
        )
    if counted_by_pytest is not None and counted_by_pytest != len(skipped):
        faults.append(
            f"pytest counted {counted_by_pytest} skipped tests, tests/conftest.py saw "
            f"{len(skipped)}: its record of the skips is broken."
        )
    if crlf_writes:
        faults.append(
            f'the tool opened a text file for writing without newline="\\n" '
            f"{len(crlf_writes)} times; on Windows its lines would end with CR LF. The "
            f"first: {crlf_writes[0]}"
        )
    return faults


def pytest_sessionfinish(session, exitstatus):
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    counted = None if reporter is None else len(reporter.stats.get("skipped", []))
    # Written as pytest writes a file it could not load: `scripts/setup.sh` shows such lines
    # and counts them, so the reason reaches the report of a machine far away.
    _faults[:] = [
        f"ERROR tests/conftest.py - {fault}"
        for fault in faults_of_the_run(
            _skipped, _crlf_writes, counted, _refused_links, _expected_failures
        )
    ]
    if reporter is None:
        for line in _faults:
            print(line, file=sys.stderr)
    elif _faults:
        # The lines are written in `pytest_terminal_summary`: here they would stand behind
        # the dots of the tests. And the last line of the run must not read as a clean run.
        reporter.stats[FAULTS_IN_THE_LAST_LINE] = list(_faults)
    if _faults and session.exitstatus == pytest.ExitCode.OK:  # an interrupted run stays that
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def database_file(database, uri, to_path=url2pathname):
    """The file an SQLite connection was asked for, as a path of this system. The tool opens
    its index by URI: `file:///C:/Users/x/index.sqlite?mode=ro` is `C:\\Users\\x\\index.sqlite`
    there, not `/C:/Users/x/index.sqlite`."""
    name = os.fspath(database)
    if uri and name.startswith("file:"):
        name = to_path(urlsplit(name).path)
    return name


@pytest.fixture(autouse=True)
def _windows_file_rules_for_every_test(request):
    """`AVALOQDOC_TEST_WINDOWS_FILES=1` runs every test under `windows_file_rules`."""
    if switched(WINDOWS_FILES):
        request.getfixturevalue("windows_file_rules")


@pytest.fixture
def windows_file_rules(monkeypatch):
    """One rule of Windows that macOS and Linux do not have: a file that is open cannot be
    deleted, renamed or replaced, by another process or by the one that has it open
    (WinError 32). Here "open" means: an SQLite connection of this process to that database
    is not closed yet; its journal counts while a transaction is open, its `-wal` and `-shm`
    files while the connection is.

    This is an imitation for the development machine, narrower than Windows itself: files
    opened in other ways are not tracked. Found on the first run on Windows (issue #38):
    `index --rebuild` deleted the index through its own open connection."""
    import sqlite3
    import traceback
    import weakref

    # On Windows `shutil.rmtree` deletes each file by its path. On macOS it goes through
    # directory descriptors, which the guard below cannot follow; made to do as Windows does.
    monkeypatch.setattr(shutil, "_use_fd_functions", False)

    live = weakref.WeakSet()
    real_connect = sqlite3.connect

    class Tracked(sqlite3.Connection):
        closed = False
        database_path = ""

        def close(self):
            self.closed = True
            super().close()

    def connect(database, *args, **kwargs):
        kwargs.setdefault("factory", Tracked)
        conn = real_connect(database, *args, **kwargs)
        name = database_file(database, kwargs.get("uri"))
        if isinstance(conn, Tracked) and name not in ("", ":memory:"):
            conn.database_path = os.path.normcase(os.path.abspath(name))
            conn.opened_at = " < ".join(
                f"{Path(frame.filename).name}:{frame.lineno}"
                for frame in reversed(traceback.extract_stack(limit=6)[:-1])
            )
            live.add(conn)
        return conn

    def holder(path):
        """Where the connection that keeps `path` open was made, or None."""
        try:
            wanted = os.path.normcase(os.path.abspath(os.fspath(path)))
        except TypeError:
            return None
        for conn in list(live):
            if conn.closed:
                continue
            db = conn.database_path
            if wanted == db or wanted in (db + "-wal", db + "-shm"):
                return conn.opened_at
            if wanted == db + "-journal" and conn.in_transaction:
                return conn.opened_at
        return None

    def refuse(path, opened_at):
        exc = PermissionError(
            13,
            "The process cannot access the file because it is being used by another process "
            f"(imitated; the connection was opened at {opened_at})",
            os.fspath(path),
        )
        exc.winerror = 32
        return exc

    def guarded(real, checked):
        def call(*args, **kwargs):
            if "dir_fd" not in kwargs and "src_dir_fd" not in kwargs:
                for index in checked:
                    opened_at = holder(args[index]) if index < len(args) else None
                    if opened_at is not None:
                        raise refuse(args[index], opened_at)
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(sqlite3, "connect", connect)
    for name, checked in (
        ("unlink", (0,)),
        ("remove", (0,)),
        ("rename", (0, 1)),
        ("replace", (0, 1)),
    ):
        monkeypatch.setattr(os, name, guarded(getattr(os, name), checked))
