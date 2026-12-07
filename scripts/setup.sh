#!/usr/bin/env bash
# Set the project up on a machine and check that it works there:
# Python 3.12 or later, .venv, the pinned packages, the offline tests, the search index.
# Runs in Git Bash on Windows and in a shell on macOS or Linux, from any directory:
#
#   bash scripts/setup.sh                 # venv, packages, tests, status
#   bash scripts/setup.sh --wheels DIR    # install the packages from a folder of wheels (no network)
#   bash scripts/setup.sh --with-browser  # also download Chromium (only for `login` and `crawl`)
#
# It can be run again at any time; an existing .venv is kept.
# Exit codes: 0 all steps done and every test passed, 1 a step failed,
# 2 the steps were done but tests failed.
set -u

WHEELS=""
WITH_BROWSER=0
while [ $# -gt 0 ]; do
  case "$1" in
    --wheels)
      if [ $# -lt 2 ]; then echo "setup: --wheels needs a folder" >&2; exit 1; fi
      WHEELS="$2"; shift 2 ;;
    --with-browser) WITH_BROWSER=1; shift ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "setup: unknown option $1 (see --help)" >&2; exit 1 ;;
  esac
done

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1

step() { printf '\n== %s\n' "$1"; }
fail() { printf '\nSETUP FAILED at: %s\n%s\n' "$1" "$2" >&2; exit 1; }

# --- 1. a Python that is new enough -------------------------------------------------------
step "1/5 Python"
PY=""
for cand in "python3" "python" "py -3"; do
  # $cand is split on purpose: "py -3" is a command with an argument.
  if $cand -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
      >/dev/null 2>&1; then
    PY="$cand"
    break
  fi
done
if [ -z "$PY" ]; then
  found=""
  for cand in "python3" "python" "py -3"; do
    v="$($cand -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null)"
    [ -n "$v" ] && found="$found $cand=$v"
  done
  fail "Python" "Python 3.12 or later is needed. Found:${found:- none of python3, python, py}."
fi
echo "using: $PY ($($PY -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])'))"

# --- 2. the virtual environment -----------------------------------------------------------
step "2/5 Virtual environment (.venv)"
venv_python() {
  if [ -x .venv/Scripts/python.exe ]; then echo ".venv/Scripts/python.exe"
  elif [ -x .venv/bin/python ]; then echo ".venv/bin/python"
  fi
}
if [ -d .venv ] && [ -z "$(venv_python)" ]; then
  fail ".venv" "A folder .venv exists but holds no Python for this machine (was it copied from
another one?). Delete the folder .venv and run this script again."
fi
if [ ! -d .venv ]; then
  $PY -m venv .venv || fail ".venv" "'$PY -m venv .venv' did not work."
  echo "created"
else
  echo "exists, kept"
fi
VPY="$(venv_python)"
[ -n "$VPY" ] || fail ".venv" "No Python found inside .venv after creating it."
"$VPY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
  || fail ".venv" "The Python inside .venv is older than 3.12. Delete the folder .venv and run
this script again."

# --- 3. the packages ----------------------------------------------------------------------
step "3/5 Packages (requirements-dev.txt)"
LOG="$(mktemp 2>/dev/null || echo "${TMPDIR:-/tmp}/avaloqdoc-setup.$$")"
trap 'rm -f "$LOG"' EXIT
if [ -n "$WHEELS" ]; then
  [ -d "$WHEELS" ] || fail "packages" "The wheels folder $WHEELS does not exist."
  "$VPY" -m pip install --disable-pip-version-check -q --no-index --find-links "$WHEELS" \
    -r requirements-dev.txt >"$LOG" 2>&1
else
  "$VPY" -m pip install --disable-pip-version-check -q -r requirements-dev.txt >"$LOG" 2>&1
fi
rc=$?
if [ $rc -ne 0 ]; then
  tail -n 15 "$LOG" >&2
  if [ -n "$WHEELS" ]; then
    fail "packages" "pip could not install from $WHEELS (exit $rc). The folder must hold a wheel
for every line of requirements-dev.txt, built for this Python version and this system."
  fi
  fail "packages" "pip could not install the packages (exit $rc). If this machine cannot reach
the package index: get a folder of wheels for this Python version and system from the
development side and run  bash scripts/setup.sh --wheels FOLDER"
fi
echo "installed"

if [ $WITH_BROWSER -eq 1 ]; then
  "$VPY" -m playwright install chromium \
    || fail "Chromium" "The download did not work. docs/operations.md, section 1, names two ways
around it (another download host, or the installed Chrome)."
fi

# --- 4. the tests -------------------------------------------------------------------------
step "4/5 Tests (offline, about one minute)"
# A test file that cannot be imported here must not hide the result of all the others.
"$VPY" -m pytest -q --continue-on-collection-errors >"$LOG" 2>&1
tests_rc=$?
# Python on Windows ends the lines of a redirected output with CR LF.
test_output() { tr -d '\r' <"$LOG"; }
summary="$(test_output | grep -E '^(=+ )?[0-9]+ (passed|failed|error)' | tail -n 1 \
  | sed -E 's/^=* *//; s/ *=*$//; s/ in [0-9.]+s.*$//')"
# The lines of pytest's short summary that name a test: "FAILED tests/test_x.py::test_name
# - reason". They are shown as pytest wrote them: a name can hold blanks and " - ", so it
# cannot be cut out of its line for certain. A captured log line can start with "ERROR" too;
# only a line whose second word starts with the tests folder names a test.
# No failure is excused: every test passes on the development machine, so each one is a
# difference between this machine and that one.
failures="$(test_output | grep -E '^(FAILED|ERROR) tests/' | sort -u)"
# A run can fail although no test did: tests/conftest.py then says why in a line of that
# form (tests skipped that should have run, a text file written with the system's line
# ends). The beginning of that reason goes into the report: the report is what comes back.
run_faults="$(printf '%s\n' "$failures" \
  | sed -n -E 's/^ERROR tests\/conftest\.py - (.{1,240}).*$/          \1/p')"
# Which tests were skipped, counted by reason (tests/conftest.py prints the line when any
# were): the total alone does not show whether the right ones were.
skips_line="$(test_output | sed -n -E 's/^Skipped, by reason: (.*)$/\1/p' | tail -n 1)"
if [ -z "$summary" ]; then
  tail -n 15 "$LOG" >&2
  fail "tests" "pytest did not run to the end (exit $tests_rc); its last lines are above."
fi
echo "$summary"
tests_failed=0
tests_detail=""
if [ -n "$failures" ]; then
  tests_failed=1
  tests_line="$summary -- FAILURES, per test file:"
  # The file stands before "::", or before the first blank when the file could not be loaded.
  tests_detail="$(printf '%s\n' "$failures" | sed -E 's/^(FAILED|ERROR) //; s/(::| ).*$//' \
    | sort | uniq -c | sed 's/^ */          /')"
  echo "failed:"
  printf '%s\n' "$failures" | sed 's/^/  /'
elif [ $tests_rc -ne 0 ]; then  # pytest says the run was not clean, and names no test
  tests_failed=1
  tests_line="$summary -- pytest ended with exit code $tests_rc"
else
  tests_line="$summary"
fi

# --- 5. what is installed, and the search index -------------------------------------------
step "5/5 Environment and search index"
env_line="$("$VPY" - <<'PYEOF'
import platform
import sqlite3
import sys

try:
    sqlite3.connect(":memory:").execute("create virtual table t using fts5(x)")
    fts5 = "yes"
except sqlite3.Error:
    fts5 = "NO"
print(
    "python %d.%d.%d, sqlite %s, fts5 %s, %s %s"
    % (*sys.version_info[:3], sqlite3.sqlite_version, fts5, platform.system(), platform.release())
)
PYEOF
)"
# `status` prints
#   output:    <output folder>/llms.txt
#   search:    <output folder>/<index file> (<what the index holds, or what to do>)
# Only the part in brackets is of use in a report. The path may hold a bracket itself and the
# text in brackets may name the path again, so nothing is searched for in the line: the
# output folder, known from the line above, is taken off the front, and what is left is
# "<index file> (<text>)", where the file name holds neither a blank nor a bracket.
status_out="$("$VPY" -m avaloqdoc status 2>&1 | tr -d '\r')"
out_folder="$(printf '%s\n' "$status_out" | sed -n 's/^output: *//p' | head -n 1)"
out_folder="${out_folder%llms.txt}"
search_line="$(printf '%s\n' "$status_out" | sed -n 's/^search: *//p' | head -n 1)"
if [ -n "$out_folder" ]; then
  search_line="${search_line#"$out_folder"}"
fi
case "$search_line" in
  *" ("*")")
    search_line="${search_line#* \(}"
    search_line="${search_line%)}"
    ;;
esac
search_line="${search_line:-status printed no search line}"
package_line="no VERSION file"
[ -f VERSION ] && package_line="$(head -n 1 VERSION)"

printf '\n==== setup report (these lines are all that needs reporting) ====\n'
printf 'package: %s\n' "$package_line"
printf 'system:  %s\n' "$env_line"
printf 'tests:   %s\n' "$tests_line"
[ -n "$tests_detail" ] && printf '%s\n' "$tests_detail"
[ -n "$run_faults" ] && printf '%s\n' "$run_faults"
[ -n "$skips_line" ] && printf 'skipped: %s\n' "$skips_line"
printf 'search:  %s\n' "$search_line"
printf '=================================================================\n'

case "$env_line" in
  *"fts5 NO"*) fail "SQLite" "This Python's SQLite has no FTS5; the search cannot work with it." ;;
esac
if [ $tests_failed -eq 1 ]; then
  printf '\nSetup is done, but tests failed that pass on the development machine.\n'
  printf 'Report the setup report above to the development side.\n'
  exit 2
fi
printf '\nSetup is done. Run the tool with: %s -m avaloqdoc --help\n' "${VPY%.exe}"
exit 0
