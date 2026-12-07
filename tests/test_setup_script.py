"""scripts/setup.sh: its static properties, and its behaviour with a stand-in for Python.

The behaviour tests run the real script in a temporary project folder. `python3`, `python`
and `py` on the PATH are one small bash script that answers what the setup asks of an
interpreter (version checks, `-m venv`, `-m pip`, `-m pytest`, `-m avaloqdoc status`) from
environment variables, so every step and every exit code can be reached offline.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import conftest
import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "setup.sh"

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason=conftest.NO_BASH)
# The stand-in is a bash script found through the PATH and copied to .venv/bin/python; that
# layout is the POSIX one. On Windows the script itself is checked by running it for real.
posix_only = pytest.mark.skipif(sys.platform == "win32", reason=conftest.NEEDS_POSIX)

FAKE_PYTHON = r"""#!/bin/bash
# Stand-in for a Python interpreter, driven by FAKE_* variables (tests/test_setup_script.py).
[ "$1" = "-3" ] && shift  # called as the Windows launcher: `py -3 ...`
ver="${FAKE_VER:-3.12.3}"
case "$(basename "$0")" in
  python3) ver="${FAKE_VER_PYTHON3:-$ver}" ;;
  py) ver="${FAKE_VER_PY:-$ver}" ;;
esac
case "$0" in  # inside a venv: the version of the interpreter that made it
  *.venv*) ver="${FAKE_VENV_VER:-$(cat "$(dirname "$0")/../made-by")}" ;;
esac
case "$1" in
  -c)
    case "$2" in
      *"(3, 12)"*)
        IFS=. read -r major minor _ <<<"$ver"
        [ "$major" -gt 3 ] || { [ "$major" -eq 3 ] && [ "$minor" -ge 12 ]; }
        exit $? ;;
      *) echo "$ver"; exit 0 ;;
    esac ;;
  -m)
    echo "$*" >>"$FAKE_TRACE"
    case "$2" in
      venv) mkdir -p "$3/bin" && cp "$0" "$3/bin/python" && echo "$ver" >"$3/made-by"; exit 0 ;;
      pip) echo "pip says no"; exit "${FAKE_PIP_RC:-0}" ;;
      pytest) cat "$FAKE_PYTEST_OUT"; exit "${FAKE_PYTEST_RC:-0}" ;;
      avaloqdoc) cat "$FAKE_STATUS_OUT"; exit 0 ;;
    esac ;;
  -) # the program on stdin is the script's own check of SQLite: run it for real,
     # unless a test wants to see what the script does with an SQLite that has no FTS5
     echo "stdin-program $0" >>"$FAKE_TRACE"
     if [ -n "${FAKE_FTS5:-}" ]; then
       cat >/dev/null; echo "python $ver, sqlite 3.45.1, fts5 $FAKE_FTS5, Test 1.0"; exit 0
     fi
     exec "$REAL_PYTHON" - ;;
esac
exit 0
"""

PASSED = "........\n1284 passed in 47.63s\n"
FAILED = """..F..E
=========================== short test summary info ============================
FAILED tests/test_a.py::test_x - AssertionError
FAILED tests/test_a.py::test_y - AssertionError
ERROR tests/test_b.py::test_z - RuntimeError
ERROR    avaloqdoc.crawl:crawl.py:12 a log line of the code under test, not a test
==================== 2 failed, 1280 passed, 1 error in 47.63s ====================
"""
IMPORT_ERROR = """=========================== short test summary info ============================
ERROR tests/test_b.py - ImportError
==================== 1280 passed, 1 error in 47.63s ====================
"""
ALL_FAILED = """=========================== short test summary info ============================
FAILED tests/test_a.py::test_x - AssertionError
============================== 1 failed in 1.00s ===============================
"""
CRASHED = "Fatal Python error: Segmentation fault\n"


def status(output_folder="/somewhere/output/", index="index.sqlite", text=None):
    """What `avaloqdoc status` prints, as far as the setup reads it."""
    text = "19863 pages, tokenizer 'porter'" if text is None else text
    return (
        "config:    config/avaloq.yaml\n"
        f"output:    {output_folder}llms.txt\n"
        f"search:    {output_folder}{index} ({text})\n"
    )


class Setup:
    """One run of the script in a prepared folder."""

    def __init__(self, folder: Path):
        self.folder = folder
        (folder / "scripts").mkdir()
        (folder / "bin").mkdir()
        (folder / "requirements-dev.txt").write_text("", encoding="utf-8")
        self.script = folder / "scripts" / "setup.sh"
        self.script.write_bytes(SCRIPT.read_bytes())
        for name in ("python3", "python", "py"):
            fake = folder / "bin" / name
            fake.write_text(FAKE_PYTHON, encoding="utf-8")
            fake.chmod(0o755)
        self.trace = folder / "trace.txt"
        self.trace.write_text("", encoding="utf-8")

    def run(
        self, *args: str, pytest_out: str = PASSED, status_out: str | None = None, **fake: str
    ) -> None:
        out = self.folder / "pytest-output.txt"
        out.write_bytes(pytest_out.encode("utf-8"))  # bytes: a test may want CR LF kept
        said = self.folder / "status-output.txt"
        said.write_bytes((status() if status_out is None else status_out).encode("utf-8"))
        env = {
            "PATH": f"{self.folder / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.folder),
            "FAKE_TRACE": str(self.trace),
            "FAKE_PYTEST_OUT": str(out),
            "FAKE_STATUS_OUT": str(said),
            "REAL_PYTHON": sys.executable,
            **{f"FAKE_{key.upper()}": value for key, value in fake.items()},
        }
        if "TMPDIR" in os.environ:
            env["TMPDIR"] = os.environ["TMPDIR"]
        done = subprocess.run(
            ["bash", str(self.script), *args],
            cwd=self.folder.parent,  # the script must find its project from any directory
            env=env,
            stdin=subprocess.DEVNULL,  # never the terminal, should the script ever read it
            capture_output=True,  # as bytes: text mode would turn CR LF into LF and hide a CR
            timeout=120,  # a defect must never turn a test into an endless run
        )
        self.code = done.returncode
        self.out, self.err = done.stdout.decode("utf-8"), done.stderr.decode("utf-8")
        self.calls = self.trace.read_text(encoding="utf-8").splitlines()

    def report(self, label: str) -> str:
        (line,) = [x for x in self.out.splitlines() if x.startswith(label + ":")]
        return line.split(":", 1)[1].strip()

    def called(self, module: str) -> list[str]:
        return [c for c in self.calls if c.startswith(f"-m {module}")]


@pytest.fixture
def setup(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return Setup(folder)


# ── static ──────────────────────────────────────────────────────────────────


@needs_bash
@posix_only  # on Windows `bash` on the PATH may be the WSL launcher, which cannot open the path
def test_the_script_is_valid_bash():
    done = subprocess.run(
        ["bash", "-n", str(SCRIPT)], capture_output=True, text=True, encoding="utf-8"
    )
    assert done.returncode == 0, done.stderr


def test_the_script_has_unix_line_ends():
    """Git Bash stops at the first line of a script that was saved with CRLF."""
    assert b"\r" not in SCRIPT.read_bytes()
    assert "*.sh text eol=lf" in (ROOT / ".gitattributes").read_text(encoding="utf-8")


def test_no_failure_is_excused():
    """The script had a list of known failures while two tests failed everywhere (issue #9).
    It is gone: a test that fails is reported, on every machine."""
    assert "KNOWN" not in SCRIPT.read_text(encoding="utf-8")


@needs_bash
@posix_only
@pytest.mark.parametrize("option", ["--help", "-h"])
def test_help_prints_the_usage_and_does_nothing_else(setup, option):
    """Run in the prepared folder, never as the real script with the machine's PATH: if the
    option were not recognised, the script would go on to a real installation and a real test
    run, which would run this test again."""
    setup.run(option)
    assert setup.code == 0 and setup.calls == [] and not (setup.folder / ".venv").exists()
    assert "bash scripts/setup.sh --wheels DIR" in setup.out
    assert "Exit codes: 0" in setup.out
    assert "set -u" not in setup.out


# ── behaviour ───────────────────────────────────────────────────────────────


@needs_bash
@posix_only
def test_a_clean_run_makes_the_venv_installs_tests_and_reports(setup):
    (setup.folder / "VERSION").write_text("docs2kb abc1234 2026-10-02\n", encoding="utf-8")
    setup.run()
    assert setup.code == 0, setup.err
    assert setup.called("venv") == ["-m venv .venv"]
    assert setup.called("pip") == [
        "-m pip install --disable-pip-version-check -q -r requirements-dev.txt"
    ]
    assert setup.called("pytest") == ["-m pytest -q --continue-on-collection-errors"]
    assert setup.called("avaloqdoc") == ["-m avaloqdoc status"]
    assert setup.called("playwright") == []
    # the check of SQLite is the venv's interpreter's business, not the one that made the venv
    assert [c for c in setup.calls if c.startswith("stdin-program")] == [
        "stdin-program .venv/bin/python"
    ]
    assert setup.report("package") == "docs2kb abc1234 2026-10-02"
    # this line comes from the script's own program, run by the real interpreter
    assert re.fullmatch(
        r"python 3\.\d+\.\d+, sqlite [\d.]+, fts5 yes, \S+ \S+", setup.report("system")
    )
    assert setup.report("tests") == "1284 passed"
    assert setup.report("search") == "19863 pages, tokenizer 'porter'"
    assert "Setup is done. Run the tool with: .venv/bin/python -m avaloqdoc --help" in setup.out


UNREADABLE = (
    "not usable: cannot read the search index /home/u (x)/p/output/index.sqlite ([Errno 13] "
    "Permission denied: '/home/u (x)/p/output/index.sqlite'): the file or its directory is "
    "not readable for this user; check the permissions"
)


@needs_bash
@posix_only
@pytest.mark.parametrize(
    ("printed", "reported"),
    [
        (status(text="missing: run build or index"), "missing: run build or index"),
        (status("C:/Users/Name (Dept)/docs2kb/output/"), "19863 pages, tokenizer 'porter'"),
        (status("C:\\Users\\Name (Dept)\\docs2kb\\output\\"), "19863 pages, tokenizer 'porter'"),
        (status(index="search.db"), "19863 pages, tokenizer 'porter'"),
        (status("/home/u (x)/p/output/", text=UNREADABLE), UNREADABLE),
        (status().replace("\n", "\r\n"), "19863 pages, tokenizer 'porter'"),
        ("config:    config/avaloq.yaml\n", "status printed no search line"),
    ],
    ids=[
        "no index yet",
        "a bracket in the folder name",
        "a Windows path",
        "another index file name",
        "a text that names the path and holds brackets",
        "CR LF line ends",
        "no search line",
    ],
)
def test_the_search_line_of_the_report_is_the_text_status_puts_in_brackets(
    setup, printed, reported
):
    """The output folder, known from the `output:` line, is taken off the front of the
    `search:` line; nothing is searched for inside the line."""
    setup.run(status_out=printed)
    assert setup.code == 0, setup.err
    assert setup.report("search") == reported and "\r" not in setup.out
    assert setup.report("package") == "no VERSION file"


@needs_bash
@posix_only
def test_failing_tests_are_shown_counted_per_file_and_give_exit_2(setup):
    setup.run(pytest_out=FAILED, pytest_rc="1")
    assert setup.code == 2
    assert setup.report("tests") == "2 failed, 1280 passed, 1 error -- FAILURES, per test file:"
    lines = setup.out.splitlines()
    at = lines.index("tests:   " + setup.report("tests"))
    assert [x.split() for x in lines[at + 1 : at + 3]] == [
        ["2", "tests/test_a.py"],
        ["1", "tests/test_b.py"],
    ]
    assert lines[at + 3].startswith("search:")  # the log line "ERROR  avaloqdoc..." is no test
    assert "conftest" not in setup.out  # and no reason of the run where tests failed
    shown = lines[lines.index("failed:") + 1 :][:3]
    assert shown == [
        "  ERROR tests/test_b.py::test_z - RuntimeError",
        "  FAILED tests/test_a.py::test_x - AssertionError",
        "  FAILED tests/test_a.py::test_y - AssertionError",
    ]
    assert "tests failed that pass on the development machine" in setup.out


@needs_bash
@posix_only
@pytest.mark.parametrize(
    ("pytest_out", "tests_line", "file_line"),
    [
        (IMPORT_ERROR, "1280 passed, 1 error", ["1", "tests/test_b.py"]),
        (ALL_FAILED, "1 failed", ["1", "tests/test_a.py"]),
    ],
    ids=["a test file that cannot be imported", "no test passed"],
)
def test_errors_alone_and_a_run_without_a_pass_also_give_exit_2(
    setup, pytest_out, tests_line, file_line
):
    setup.run(pytest_out=pytest_out, pytest_rc="1")
    assert setup.code == 2
    assert setup.report("tests") == f"{tests_line} -- FAILURES, per test file:"
    assert file_line in [x.split() for x in setup.out.splitlines()]


ODD_NAMES = """=========================== short test summary info ============================
FAILED tests/test_a.py::test_x[a b] - AssertionError: one - two
FAILED tests/test_a.py::test_x[c - d]
FAILED tests/test_c.py::test_q[a:b:c - + *] - assert 1 == 2
==================== 3 failed, 1280 passed in 47.63s ====================
"""


@needs_bash
@posix_only
@pytest.mark.parametrize("line_end", ["\n", "\r\n"], ids=["LF", "CR LF"])
def test_names_with_blanks_and_dashes_are_shown_whole_and_counted_by_file(setup, line_end):
    """A parametrized test can carry blanks, colons and " - " in its name, pytest leaves the
    reason out when the line is long, and Python on Windows ends the lines of a redirected
    output with CR LF. The lines are shown as written; only the file is taken out of them."""
    setup.run(pytest_out=ODD_NAMES.replace("\n", line_end), pytest_rc="1")
    assert setup.code == 2 and "\r" not in setup.out
    lines = setup.out.splitlines()
    assert "  FAILED tests/test_a.py::test_x[a b] - AssertionError: one - two" in lines
    assert "  FAILED tests/test_a.py::test_x[c - d]" in lines
    assert "  FAILED tests/test_c.py::test_q[a:b:c - + *] - assert 1 == 2" in lines
    at = lines.index("tests:   3 failed, 1280 passed -- FAILURES, per test file:")
    assert [x.split() for x in lines[at + 1 : at + 3]] == [
        ["2", "tests/test_a.py"],
        ["1", "tests/test_c.py"],
    ]


@needs_bash
@posix_only
def test_a_run_pytest_calls_unclean_gives_exit_2_even_when_no_test_line_is_found(setup):
    """The exit code does not hang on the reading of pytest's text alone."""
    odd = "FAILED elsewhere/test_z.py::test_a - boom\n1 failed, 10 passed in 1.00s\n"
    setup.run(pytest_out=odd, pytest_rc="1")
    assert setup.code == 2
    assert setup.report("tests") == "1 failed, 10 passed -- pytest ended with exit code 1"

    setup.run(pytest_out=PASSED, pytest_rc="5")
    assert setup.code == 2 and setup.report("tests").endswith("pytest ended with exit code 5")


REASON = (
    '1 tests were skipped for a reason that does not hold on this machine or is not known: "needs '
    'a user for whom file permissions count (not root, not Windows)". The first: '
)
LONG_NAME = "tests/test_search_states.py::test_index_in_every_state_and_search_after_it[read_only]"
RUN_FAULT = (
    "........\n"
    f"ERROR tests/conftest.py - {REASON}{LONG_NAME}\n"
    "Skipped, by reason: 1 file permissions\n"
    "8 passed, 1 skipped, 1 faults of the run (the ERROR lines above) in 1.00s\n"
)
SKIPS = "Skipped, by reason: 72 file permissions, 38 no symbolic links, 29 POSIX stand-in"


@needs_bash
@posix_only
def test_a_fault_of_the_run_that_names_no_test_is_shown_with_its_reason(setup):
    """`tests/conftest.py` fails a run in which no test failed (a skip that hides tests, a
    text file with the system's line ends) and says why in a line like pytest's line for a
    file it could not load. `test_portability.py` reads that line back from a real run."""
    setup.run(pytest_out=RUN_FAULT, pytest_rc="1")
    assert setup.code == 2
    assert setup.report("tests") == (
        "8 passed, 1 skipped, 1 faults of the run (the ERROR lines above) -- FAILURES, per test file:"
    )
    lines = setup.out.splitlines()
    at = lines.index("tests:   " + setup.report("tests"))
    assert lines[at + 1].split() == ["1", "tests/conftest.py"]
    # The reason is in the report itself, cut to what a hand can copy from a screen: the
    # reason whole, and enough of the test's name to find it.
    in_report = lines[at + 2].strip()
    assert in_report == (REASON + LONG_NAME)[:240] and len(in_report) == 240
    assert (
        '(not root, not Windows)". The first: tests/test_search_states.py::test_index_in_every'
        in in_report
    )
    assert lines[at + 3] == "skipped: 1 file permissions" and lines[at + 4].startswith("search:")
    (shown,) = [line for line in lines if line.startswith("  ERROR tests/conftest.py - ")]
    assert shown.endswith(LONG_NAME)


@needs_bash
@posix_only
@pytest.mark.parametrize("line_end", ["\n", "\r\n"], ids=["LF", "CR LF"])
def test_the_report_says_which_tests_were_skipped_by_reason(setup, line_end):
    """The total alone does not show whether the right tests were skipped on a machine far
    away. `tests/conftest.py` counts them by reason in one line, when any were skipped."""
    # What a test printed stands above the line of the run itself; the same words inside a
    # line are no such line.
    printed_by_a_test = "Skipped, by reason: 9 of a test's own output"
    inside_a_line = "E   AssertionError: Skipped, by reason: 7 in a message"
    logged = "WARNING  avaloqdoc: Skipped, by reason: 3 in a line of the log"
    output = (
        f"........\n{printed_by_a_test}\n{inside_a_line}\n{SKIPS}\n{logged}\n"
        "1610 passed, 139 skipped in 60.00s\n"
    ).replace("\n", line_end)
    setup.run(pytest_out=output)
    assert setup.code == 0 and setup.report("tests") == "1610 passed, 139 skipped"
    assert "\r" not in setup.out  # `splitlines` below would take CR LF for one line end
    lines = setup.out.splitlines()
    at = lines.index("tests:   1610 passed, 139 skipped")
    assert lines[at + 1] == "skipped: 72 file permissions, 38 no symbolic links, 29 POSIX stand-in"
    assert lines[at + 2].startswith("search:")

    setup.run(pytest_out=PASSED)  # nothing skipped: the report is the four lines
    assert not [line for line in setup.out.splitlines() if line.startswith("skipped:")]


@needs_bash
@posix_only
def test_a_test_run_that_did_not_finish_is_a_failed_step(setup):
    setup.run(pytest_out=CRASHED, pytest_rc="139")
    assert setup.code == 1
    assert "SETUP FAILED at: tests" in setup.err and "Segmentation fault" in setup.err
    assert "setup report" not in setup.out


@needs_bash
@posix_only
def test_a_failed_package_installation_stops_before_the_tests(setup):
    setup.run(pip_rc="1")
    assert setup.code == 1
    assert "SETUP FAILED at: packages" in setup.err and "pip says no" in setup.err
    assert "--wheels FOLDER" in setup.err
    assert setup.called("pytest") == []


@needs_bash
@posix_only
def test_wheels_installs_from_the_folder_without_the_package_index(setup):
    wheels = setup.folder / "wheels"
    wheels.mkdir()
    setup.run("--wheels", str(wheels))
    assert setup.code == 0
    assert setup.called("pip") == [
        "-m pip install --disable-pip-version-check -q --no-index "
        f"--find-links {wheels} -r requirements-dev.txt"
    ]

    setup.run("--wheels", str(setup.folder / "no-such-folder"))
    assert setup.code == 1 and "does not exist" in setup.err


@needs_bash
@posix_only
def test_with_browser_downloads_chromium(setup):
    setup.run("--with-browser")
    assert setup.code == 0 and setup.called("playwright") == ["-m playwright install chromium"]


@needs_bash
@posix_only
def test_an_old_python_is_refused_with_the_versions_found(setup):
    setup.run(ver="3.11.9")
    assert setup.code == 1
    assert (
        "Python 3.12 or later is needed. Found: python3=3.11.9 python=3.11.9 py -3=3.11.9."
        in setup.err
    )
    assert not (setup.folder / ".venv").exists() and setup.calls == []

    setup.run(ver="3.13.0")
    assert setup.code == 0 and "using: python3 (3.13.0)" in setup.out


@needs_bash
@posix_only
def test_the_windows_launcher_is_used_when_it_is_the_only_new_enough_python(setup):
    """On Windows `python3` and `python` can be missing or old while `py -3` works."""
    setup.run(ver_python3="3.9.6", ver="3.11.9", ver_py="3.12.7")
    assert setup.code == 0, setup.err
    assert "using: py -3 (3.12.7)" in setup.out
    assert setup.called("venv") == ["-m venv .venv"]


@needs_bash
@posix_only
def test_an_existing_venv_is_kept_and_one_without_python_is_reported_not_deleted(setup):
    setup.run()
    marker = setup.folder / ".venv" / "marker"
    marker.write_text("mine", encoding="utf-8")
    setup.trace.write_text("", encoding="utf-8")
    setup.run()
    assert setup.code == 0 and "exists, kept" in setup.out
    assert setup.called("venv") == [] and marker.exists()

    shutil.rmtree(setup.folder / ".venv" / "bin")
    setup.run()
    assert setup.code == 1 and "holds no Python for this machine" in setup.err
    assert marker.exists()  # reported, not removed


@needs_bash
@posix_only
def test_a_kept_venv_with_an_old_python_is_refused(setup):
    setup.run()
    setup.run(venv_ver="3.11.2")
    assert setup.code == 1 and "The Python inside .venv is older than 3.12" in setup.err


@needs_bash
@posix_only
def test_an_sqlite_without_fts5_is_a_failed_step_after_the_report(setup):
    setup.run(fts5="NO")
    assert setup.code == 1
    assert "fts5 NO" in setup.report("system") and "SETUP FAILED at: SQLite" in setup.err


@needs_bash
@posix_only
@pytest.mark.parametrize("args", [["--nope"], ["--wheels"]])
def test_wrong_options_are_refused_before_anything_is_done(setup, args):
    setup.run(*args)
    assert setup.code == 1 and setup.calls == [] and not (setup.folder / ".venv").exists()
