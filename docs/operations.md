# Operations guide

How to install, run, schedule, monitor and troubleshoot `avaloqdoc`. Architecture and design
rationale live in [architecture.md](architecture.md).

All commands below are run from the project root. `.venv/bin/python -m avaloqdoc --help` lists
the sub-commands; every one accepts `--config <path>` (default `config/avaloq.yaml`) and `-v`.

## 1. Installation

Requirements: macOS (Windows: section 1.1), Python 3.12, an Avaloq Community account with access to docs.avaloq.com.

```sh
bash scripts/setup.sh --with-browser                  # venv, packages, Chromium, tests, status
cp .env.example .env                                  # then fill in the two credentials
```

`scripts/setup.sh` does the installation and checks it, on macOS and in Git Bash on Windows:
it looks for a Python 3.12 or later, creates `.venv` (an existing one is kept), installs
`requirements-dev.txt`, runs the offline tests and asks `status` for the search index. It can
be run again at any time. By hand the same is `python3 -m venv .venv`,
`.venv/bin/pip install -r requirements-dev.txt`, `.venv/bin/python -m playwright install
chromium`, `.venv/bin/pytest`.

| Option | Effect |
|---|---|
| `--with-browser` | Also downloads Chromium. Needed for `login` and `crawl` only. |
| `--wheels DIR` | Installs the packages from a folder of wheels instead of the package index, for a machine without access to it. The folder must hold a wheel for every line of `requirements-dev.txt`, for that machine's Python version and system. Not a way around a company's own package repository: where `pip` is pointed at one, install from it and keep the lock files at versions it holds. |

It ends with a report of four lines (five where tests were skipped), short enough to be typed
off the screen:

```
==== setup report (these lines are all that needs reporting) ====
package: docs2kb cc2b13d 2026-10-02
system:  python 3.12.3, sqlite 3.45.1, fts5 yes, Darwin 25.6.0
tests:   1328 passed
search:  19863 pages, tokenizer 'porter unicode61 remove_diacritics 2'
=================================================================
```

`package` is the first line of the file `VERSION`, which is written when a package for
another machine is made (a checkout has none). `search` is what `status` says of the search
index: its page count, or `missing: run build or index` where there is no output yet.

Every test passes on the development machine (since issue #9 was fixed on 2026-10-02) and no
failure is excused, so `tests` must show no failure. If tests fail, the script prints the
lines pytest wrote for them, the `tests` line reads `... -- FAILURES, per test file:` and is
followed by a count for each test file, and the script ends with exit code 2. A run can fail
although no single test did (tests were skipped that should have run, or the tool wrote a
text file with the system's line ends): the count then names `tests/conftest.py`, and one
more line gives the beginning of the reason; report that line too.

Where tests were skipped, a line `skipped:` counts them by reason. On the development machine
nothing is skipped in an ordinary run. On Windows, with an account that may not create
symbolic links, the tests that the suite counts for each reason give: `72 file permissions,
38 no symbolic links, 31 POSIX stand-in, 5 open files`, and up to three `build kept in
memory` (counted on the development machine on 2026-10-03, not yet seen on Windows). Another
mix, or `other`, is worth reporting. Exit code 1
means a step failed; the message says which and what to do.

`.env` holds `AVALOQ_USERNAME`, `AVALOQ_PASSWORD` and, only for accounts with TOTP-based MFA,
`AVALOQ_TOTP_SECRET`. The file is git-ignored. Keep the checkout outside any cloud-synced folder
(it lives in `~/Projects/AvaloqDocPrcs` since 2026-09-30) so the credentials and the browser
session under `data/` never leave this machine.

If the Chromium download stalls (observed 2026-09-14), either retry with
`PLAYWRIGHT_DOWNLOAD_HOST=https://playwright.download.prss.microsoft.com`, or set
`auth.browser_channel: "chrome"` in the config to use the installed Google Chrome instead.

### 1.1 On Windows (Git Bash)

First installed on a company laptop on 2026-10-02: Windows 11, Python 3.12.10, SQLite 3.49.1.
`scripts/setup.sh` ran through, `status` and `search` read the output made on macOS, and 114
tests failed that pass on macOS. The changes have been tried on
macOS under an imitation of the Windows rules, not yet on Windows itself.

The package versions in the lock files are the ones the company's package repository holds
(`lxml 6.1.0`, `markdownify 1.2.2`, `ruff 0.15.12`; the development machine had 6.1.3, 1.2.3
and 0.16.7, which could not be installed there). A version raised here must exist there first.

Run every command in Git Bash, from the project root. Where this guide writes
`.venv/bin/python`, write `.venv/Scripts/python`, with forward slashes: Git Bash drops a
backslash, so `.venv\Scripts\python` is not found.

**Keep the project folder's path short**: `C:\Users\<username>\docs2kb`. The folder may have
any name, the code uses no path above the project root; `docs2kb` is the name used here. The
longest file under `output/` has a path of 207 characters from the project root, and Windows
refuses a path of more than 259 characters unless long paths are enabled. In a folder directly
under `C:\Users\<username>\` that leaves 41 characters: **the user name and the folder name
together must not be longer than 41 characters**. Unpack `output/` inside that folder, not
somewhere else first.

A copy of `output/` outside the project folder goes into a second folder next to it, for
example `C:\Users\<username>\docs2kb-p1`. The same limit applies to it.

```sh
bash scripts/setup.sh                                 # about two minutes
```

The script is the one of section 1; on Windows it uses `python`, or the `py` launcher, and
`.venv/Scripts/python`. Its report must show no failure in the `tests` line and a page count
in the `search` line. Some tests are skipped on Windows and say why: those that make a
symbolic link (an ordinary account may not), those that delete or replace an index that is
open (Windows does not allow it), those that need file permissions, and those that run bash.
A `tests` line with `FAILURES`
is a difference between Windows and macOS: report the lines of the report, with the counts
per test file, to the development side. By hand the same is `python -m venv .venv`,
`.venv/Scripts/python -m pip install -r requirements-dev.txt`,
`.venv/Scripts/python -m pytest -q`.

A laptop that only uses the output needs nothing more than `output/` in the project folder
before the script is run. No `.env`, no `login`, no Chromium. To crawl from that laptop, also
create `.env` as in section 1 and run `bash scripts/setup.sh --with-browser`.

To rebuild the output there without crawling, `data/raw/` and `data/state.json` from the
machine that crawled are enough for `build`; never copy `data/profile/` or
`data/storage_state.json`, they hold the login session.

For Claude Code's permission setting (section 4.2) the pattern on Windows is
`Bash(.venv/Scripts/python -m avaloqdoc search:*)`.

## 2. First login

```sh
.venv/bin/python -m avaloqdoc login
```

Opens a visible browser, fills the Keycloak form from `.env`, waits for the site to load and
stores the session in `data/profile/` and `data/storage_state.json`. If MFA is prompted and no
TOTP secret is configured, complete it by hand in the window (10-minute timeout).

`login --headless` does the same without a window and fails with exit code 2 if anything needs a
human.

## 3. Crawling

### 3.1 Try a section first

```sh
.venv/bin/python -m avaloqdoc crawl --section "ABR/S"
.venv/bin/python -m avaloqdoc build
```

`--section` matches a TOC breadcrumb level or a topic title, case-insensitively, and may be
repeated. It keeps only those topics and does not follow in-content links. To find names, look at
the `## ` headings in `output/llms.txt` or the `Path:` line at the top of any generated page. The
top-level areas of Avaloq Core are: ABR/S, Channels, Client Management, Investment Management,
Trading & Back Office, Lending & Credit, Payments, Business Support, Treasury & Risk,
Compliance & Legal Reporting, Operations, Technology, Platform Services, Glossary.
Type names with ordinary spaces: the TOC's no-break and zero-width spaces are folded on both
sides of the comparison.

A single topic can be fetched by its title, e.g. `--section "Source type: DDIC"`.

A name or path level that is empty (for example a trailing ` > `) is rejected with exit code 1
before the browser opens, because an ignored filter would silently become a full-site crawl.

When a name is not unique in the TOC, give the breadcrumb path with ` > ` between levels:

```sh
.venv/bin/python -m avaloqdoc crawl --section "Technology > APIs > AMI Web Services > Containerized Architecture"
```

The levels must be consecutive and in order, but the path may start anywhere (the manual name
`Avaloq Core` can be omitted) and may end on a topic title. Repeating `--section` ORs the filters.

To make a section filter permanent for the scheduled job, set `flare.sections` in
`config/avaloq.yaml`.

### 3.2 Full crawl

```sh
.venv/bin/python -m avaloqdoc run            # crawl + build
```

Roughly 22,800 topics at ~1.9 s each (0.4 s request + 1 s delay + 0..1 s jitter): about 12 hours
the first time (measured 2026-09-24/25: 22,802 topics, ~1.9 s per fetched page, TOC loading
~3 min per run, build ~6.5 min), or spread it with `--max-minutes` (section 3.3). Run it under `nohup` or via
the scheduler so a closed terminal does not stop it:

```sh
nohup .venv/bin/python -m avaloqdoc run > data/logs/first-run.log 2>&1 &
```

### 3.3 Useful flags

| Flag | Effect |
|---|---|
| `--max-pages N` | Stop after N fetched pages (resumed pages do not count). The root is then marked incomplete and will be revisited. |
| `--max-minutes N` | Stop after N minutes of wall-clock time, save state, exit 0. Overrides `site.max_run_minutes`. The budget includes TOC loading (~4 min), so give it at least 10. Use it to spread a full crawl over several nights, e.g. `--max-minutes 120`. |
| `--force` | Ignore publish stamps and resume data; re-fetch everything in scope. |
| `--headed` | Show the browser during `crawl`/`run`/`probe`. |
| `--section NAME` | See 3.1. |

### 3.4 What a rerun does

1. Opens each root and reads its publish stamp (a few seconds).
2. If the root's publish stamp is unchanged since the last complete crawl with the same section
   filter, skips the root.
3. Otherwise loads the TOC (97 paced chunk requests, ~3.5 min for Avaloq Core), then walks the
   queue, skipping pages already fetched under the current stamp, and sends `If-Modified-Since`
   for the rest.

So an interrupted crawl resumes where it stopped, and a night without an Avaloq publish costs
about a minute.

### 3.5 Rate limiting and backoff

The site is behind Cloudflare. To avoid being throttled or blocked the crawler:

- sleeps `delay_seconds` plus a random `0..delay_jitter` seconds after every request (defaults
  1 s + up to 1 s, so about one request every 1.5 s), including between TOC chunk fetches;
- treats `429`, `503`, a response carrying Cloudflare's `cf-mitigated` header, or a Cloudflare
  challenge page (`/cdn-cgi/challenge-platform`, `cf-chl-`, `<title>Just a moment`) as
  **throttled**, for pages and for TOC files alike: the URL goes back to the front of the queue,
  nothing is recorded for it, the crawler sleeps `Retry-After` if given or an exponential backoff
  (`backoff_initial_s` doubling up to `backoff_max_s`), and the base delay is doubled for the
  rest of the run, up to `backoff_initial_s`;
- gives up on a URL after three throttle answers so one page cannot starve the run; the URL is
  retried next run;
- stops itself after `max_throttle_stops` throttle responses in a row (no success in between),
  or after `max_consecutive_errors` network errors / other `5xx` in a row (an outage), saving
  state and exiting 0. A `5xx` never evicts a cached copy. The next run resumes where it stopped.

A URL dropped this run (error, or repeated throttling) leaves its root **incomplete**, so the
next run reloads the TOC and retries it even if Avaloq has not republished. A stop shows in the
log as `Stopping crawl: throttled` (or `errors`, `time budget`) and in the final line as
`stop_reason=...`; `stop_reason=page limit` marks a `--max-pages` stop.

## 4. Building the output

```sh
.venv/bin/python -m avaloqdoc build
```

Reads `data/state.json` and `data/raw/`, writes:

| File | Content |
|---|---|
| `output/llms.txt` | Top-level index. With up to 800 pages it lists every page: one `## ` section per top-level TOC area, one `- [title](path): summary` line per page. Above that it lists the section indexes instead. |
| `output/<section>/llms.txt` | Section index, written only when the output is too large for one file. Lists the section's pages, or `<sub-section>/llms.txt` files if the section itself has more than 800 pages. |
| `output/pages/**.md` | One file per topic: title, `Source:` URL, `Fetched:` date, `Path:` breadcrumbs, body. |
| `output/llms-full.txt` | All pages concatenated. Off by default (`output.write_full: true` turns it on; about 80 MB at full scope). |
| `output/index.sqlite` | Search index over the pages (section 4.2), about 111 MB at full scope. |

At full scope `build` logs `Wrote 181 index files, largest treasury-risk/llms.txt with 777
entries (cap 800)`. No index file is larger than `output.index_max_entries`; a section that
cannot be split further is written whole and reported with a `WARNING ... over the cap` line.
To read the index, start at `output/llms.txt` and follow the link of the matching section.

Why 800: a file-read tool refuses files above 256 KB, and at about 255 bytes per entry 800
entries stay near 200 KB. This check must print nothing:

```sh
find output -name llms.txt -not -path 'output/pages/*' -size +256k
```

An index with more than 200 entries starts with a note telling its reader to search it for a
keyword rather than read it through, because one read returns only about 200 entries. The cap
is a setting and may be changed on site: a lower value gives smaller files and more levels
(500: 306 files, 200: 731 files up to six levels deep). Rerun `build` after changing it.

`build` is cumulative: it renders every page currently in the manifest, including earlier section
crawls. Stale page files whose URL is no longer in the manifest are deleted from `output/pages/`.

If `build` prints `Nothing to build: the configuration leaves out every page of every Flare
root` and exits with code 1, the output was not touched. The config then names no root that
the stored pages belong to, or excludes every section: check `flare.roots` (the URL of the
webhelp entry page) and `flare.exclude_sections`. `build` also exits 1 with `cannot write the
index of ...` when a symbolic link, or a file or directory of the wrong kind, sits where an
index file has to go; the message names the path to remove or rename.

Pages fetched from a root that is no longer in `flare.roots` are left out of the output (the log
says `Left out N pages from roots no longer in flare.roots`) but stay in the manifest and in
`data/raw/`. This is how the standalone `/glossary/` root was retired on 2026-09-30: it repeats
`/abs/Glossary/*`. The same holds for `flare.exclude_sections` (shipped: `PDF Documentation`,
stub pages that only link PDF copies of topics): those topics are neither crawled nor built, the
log says `Left out N pages in excluded sections [...]`, and data already fetched stays in place.
Remove a name from the list and the next `build` emits its pages again; the next `crawl` fetches
what is missing. To bring a root back, list it under `flare.roots` again and, for the glossary,
remove its `site.deny` pattern; `build` then emits its pages without a crawl.

Code blocks carry the language the source names (```` ```sql ````, ```` ```plsql ````, ...). A table
with multi-line code in a cell is written as `<table>` / `<tr>` / `<td>` lines with Markdown
inside the cells, so the code keeps its line breaks; every other table is a pipe table.
After changing `avaloqdoc/extract.py`, `scripts/measure_corpus.py` reports how the whole corpus
converts (about 30 s, offline).

`build` ends with the search index: `Search index .../output/index.sqlite: 19863 pages (0
added, 0 updated, 0 removed, 19863 unchanged)`. Only pages whose text changed are re-indexed,
and when nothing changed the file is not written to; the step takes 4 to 7 s alone, from
nothing or with nothing to do alike (reading the 19,863 page files is most of it), and up to
20 s at the end of a `build`. Before updating, it checks the index (SQLite's `quick_check`,
FTS5's `integrity-check` and that both tables name the same pages, together about a second);
an index that is damaged is deleted and built again from the pages, with the warning `the
search index ... is damaged (...); building it again from the page files`. A change of
`search.tokenizer` rebuilds the tables in place and compacts the file afterwards (`VACUUM`,
under a second); pages that disappear leave free space inside the file, which later updates
reuse and `index --rebuild` gives back.

`build` looks at the index file before it writes anything, and exits 1 with `output/`
untouched if it can see that it could not update the index afterwards: a file that is not a
search index of this tool, a symbolic link or a directory sits at `output/index.sqlite` or at
the name of its journal (`output/index.sqlite-journal`, `-wal`, `-shm`); the index, its
journal or `output/` is not writable or not readable for this user (`cannot write the search
index ...` in these cases); or this Python's SQLite has no FTS5 (`this Python's SQLite has no
FTS5 full-text module`). Section 4.4 has the table.

Three things it cannot see beforehand. If one of them happens, `build` exits 1 after the pages
and the `llms.txt` files were written, and the index is the old one: another process holds the
index at that moment (`is in use by another avaloqdoc process`), the disk fills up while the
index is written (`database or disk is full`), or a damaged index could not be replaced (`is
damaged (...) and could not be replaced`). Remove the cause and run `avaloqdoc index`; the
pages need no second `build`.

### 4.1 Starting over (`clean`)

```sh
.venv/bin/python -m avaloqdoc clean --dry-run     # list what would go
.venv/bin/python -m avaloqdoc clean               # asks "proceed? [y/N]"
.venv/bin/python -m avaloqdoc clean --keep-index  # same, but keep the index files
```

`clean` deletes `data/raw/`, `data/state.json` (and leftover `.state-*.json` temp files),
`data/probe.html`, `output/pages/`, `output/llms.txt`, the section indexes
(`output/<section>/.../llms.txt`, removed file by file), `output/llms-full.txt` and the search
index `output/index.sqlite` with the journal files next to it (only if the index is one this
tool wrote, or an empty file; a file of someone else at that name is listed as `left alone:`
with the reason). Because the
manifest is gone, the next `run` ignores publish stamps and re-fetches everything (about 12 h for
a full crawl). `--keep-index` leaves the index files and the search index in place as a
reference copy of the last build; note they then point to pages that no longer exist until the
next `build`.

It never touches the login (`data/profile/`, `data/storage_state.json`), `.env` or
`data/logs/`, and refuses to run if a configured path would contain one of those. Without a
terminal it needs `--yes`, so a scheduled job cannot wipe the cache by accident.

### 4.2 Searching the output (`search`)

```sh
.venv/bin/python -m avaloqdoc search "What does the base parameter avq.aml_prn configure?"
.venv/bin/python -m avaloqdoc search it.log_begin --limit 5
.venv/bin/python -m avaloqdoc search "prevent endless loop" --section "ABR/S"
.venv/bin/python -m avaloqdoc search "work items" --section "Lending & Credit > Credit Management"
```

`search` needs only `output/` (the pages and `index.sqlite`) and the config file: no login, no
network, no `data/`. It answers in about 0.2 s. What to type: an identifier exactly as it
appears in code, a few words, or a whole question. Every word counts on its own; a page does
not have to contain all of them. Punctuation is never read as a search operator.

Each result is four lines:

```
1. <page title>
   Path: <section> > <subsection> > <chapter>
   File: /.../output/pages/abs/<section>/<page>.md
   Text: ... the words around the [matching] [words] of the page ...
```

`Path` is the page's place in the documentation, `File` is the Markdown file to open, `Text`
is an excerpt of the page with the matching words in brackets (the start of the page, without
brackets, if the words match only in the title or the path). Choose the page from these lines;
open only the one that fits.

| Option | Meaning |
|---|---|
| `--section NAME` | Only pages under that breadcrumb name (any level, letter case ignored). `A > B` means level A directly followed by level B. Repeatable. A name that no page is under is an error that lists the top-level sections. |
| `--limit N` | Number of results (default `search.limit`, 20). |
| `--json` | The same results as JSON (`file` relative to `output_dir`, plus `url` and `score`). |
| `--eval FILE` | Measure the search instead of searching: section 4.3. Takes no query and none of the options above. |

If the right page is not among the results: search again with the words the results use for
the subject (the titles and excerpts show the documentation's vocabulary), or narrow with
`--section`. A search for a concept in words the documentation does not use can find nothing
useful; that limit is what section 4.3 measures.

Exit code 0 also when nothing matches (the output says `No page matches ...`, or `No page under
section ... matches ...`); 1 for an error, with the reason on stderr.

**From Claude Code or Gemini CLI.** The agent needs to be told that the command exists and how
to read its output; the section "Looking something up in the Avaloq documentation" in
`CLAUDE.md` does that for every Claude Code session started in a checkout of this repository,
`GEMINI.md` holds the same section word for word for Gemini CLI (which reads that file name,
not `CLAUDE.md`). The two
are kept the same by a test (`tests/test_agent_files.py`): change `CLAUDE.md` first, then copy. Claude Code asks before it runs a shell command; to let it
search without asking, allow the command in its settings (Claude Code's `/permissions`,
pattern `Bash(.venv/bin/python -m avaloqdoc search:*)`). `search` needs the checkout's
`avaloqdoc/` package (it is not installed into the venv), `config/` and `output/`;
a golden query file only for `--eval`.

### 4.3 Measuring the search (`search --eval`)

```sh
.venv/bin/python -m avaloqdoc search --eval golden_queries.yaml
```

Runs the queries of a golden query file against `output/index.sqlite` and prints one line per
query with the position of the expected page, then the hit rates per query type. No model is
involved.

The golden query file is written from the documentation, so it is **not part of this
repository**: write your own and keep it out of version control (`golden_queries.yaml` in the
checkout is git-ignored). It is a YAML list; the page names below are invented:

```yaml
- id: parameter-example            # unique short name
  type: identifier                 # identifier = the developer already holds a name from code
  query: "What does the base parameter abc.example configure?"
  expect:                          # page files relative to output/; any one of them is a hit
    - pages/abs/some_section/base_parameter_abc-example.md
- id: loop-example
  type: concept                    # concept = the developer describes it in their own words
  query: "How do I make sure a loop cannot run forever?"
  expect:
    - pages/abs/some_section/some_page.md
  section: "Some Section"          # optional: a name (or a list of names) passed as --section
  gap: medium                      # optional: small, medium or large; how far the wording is
                                   # from the page's; shown, not used for the rates
  notes: what the documentation calls the subject   # optional
```

A key the format does not know is an error. Use documentation content only, never company
data.

With the shipped configuration, the corpus of 2026-09-30 (19,863 pages) and a set of 32
queries (15 identifier, 17 concept):

```
type         queries    top-1    top-5
identifier        15    93.3%   100.0%
concept           17    52.9%    70.6%
all               32    71.9%    84.4%
```

Three of those 17 concept queries were written knowing their pages; on the other 14 the
concept rates are 42.9% and 64.3%.

`top-1` = the expected page is the first result, `top-5` = it is among the first five. `miss`
in the list means it is not among the first 20; `no page` means the expected page is not in
this index (the output covers only some sections, or Avaloq renamed the page: correct the file
name in the golden file). Queries with `no page` are left out of the rates.

Use it after changing `search.weights` or `search.tokenizer`, after a new crawl, and before
and after a change to query building, ranking or the indexed text. The concept top-5 rate is
the number the roadmap's Phase 4 decision refers to (below 70 %: see
[search-roadmap.md](search-roadmap.md); with 17 queries one query is 5.9 points, so a value
near 70 % does not settle it alone).

### 4.4 Rebuilding the search index (`index`)

```sh
.venv/bin/python -m avaloqdoc index             # bring the index in step with output/pages/
.venv/bin/python -m avaloqdoc index --rebuild   # delete the index and build it from nothing
```

`build` already does this; `index` is for a machine that has the output but not `data/`, and
for repair. It reads the page files only.

`index` is the one command for every state of the index file. If the index is missing,
empty, unfinished, from an older version, built with another tokenizer (also one that the
SQLite on this machine does not have), switched to WAL mode by another program or damaged,
`index` makes it complete; if it cannot, its message says what is in the way. `--rebuild`
does the same from nothing. It is needed only where a message names it, or if something looks
wrong although no command complains. Neither deletes an index that another process holds for
writing (the lock is held from before the check to the end of the update); both then say `in
use`. A second `index` started during the first waits up to five seconds for the lock and
then says `in use` too. A process whose file was deleted and replaced under it (a `--rebuild`
or a repair that ran at the same moment, an `rm` or a copy tool at work on `output/`) says
`was removed or replaced by another process ...; run the command again` instead of writing
into a file without a name.

What each command says in each state of `output/index.sqlite` (the texts are parts of the
messages; `tests/test_search_states.py` holds this table as a test):

| State of the index file | `search` | `status`, line `search:` | `index` / `build` |
|---|---|---|---|
| complete | results | `(N pages, tokenizer ...)` | updates it |
| missing | `no search index at ...; run avaloqdoc build ... or avaloqdoc index` | `missing: run build or index` | builds it |
| empty file (a build died at once) | `is empty ...; run avaloqdoc index` | `not usable: ... is empty` | builds it |
| marked but without content, or of another schema version | `is incomplete or from another version ... If a build or an index is running right now, wait for it to finish; otherwise run avaloqdoc index` | `not usable: ... incomplete` | builds it |
| a first build was killed | the first command after the kill: `was left unfinished by an interrupted build, and there is no earlier complete index ...; run avaloqdoc index`. Every later one, and the first one too if the build was killed before it wrote to the file: the text of the row above or of the row "empty file" | `not usable: ... unfinished`, later `... incomplete` or `... is empty` | builds it |
| an update was killed | results from the last complete index, with the warning `an interrupted build had left the search index unfinished; it is back at its last complete state` | `(N pages, ...)`, same warning on stderr | brings it up to date |
| damaged | `is damaged (...); run avaloqdoc index` as soon as a query touches the damage; until then results, which can be incomplete | `not usable: ... is damaged` | warns `is damaged (...); building it again from the page files`, then builds it |
| built with a tokenizer that the SQLite of this Python does not have | `was built with a tokenizer that this Python's SQLite does not have (...); run avaloqdoc index` | `not usable: ... was built with a tokenizer ...` | warns `was built with a tokenizer ...; building it again from the page files`, then builds it with `search.tokenizer` |
| switched to WAL mode by another SQLite program | `was switched to WAL mode by another program ...; run avaloqdoc index, which switches it back` | `not usable: ... WAL mode` | switches it back and updates it; if that program still has the file open: `is in WAL mode and cannot be switched back while another program has it open; close that program` |
| another process is writing it (a `build`, an `index`) | results from the last complete index, or `is in use by another avaloqdoc process ...; try again in a minute` | `(N pages, ...)`, or `not usable: ... in use` | after five seconds `is in use by another avaloqdoc process`; so does `index --rebuild`, which deletes nothing then |
| a file this tool did not write (also a database of another program, and an index of this tool whose SQLite magic or application id is damaged) | `is not a search index this tool wrote. Move that file away, or set search.index_file to another name; then run avaloqdoc index` | `not usable: ... is not a search index this tool wrote` | refuses: `exists and is not a search index this tool wrote`; remove or rename the file, then run the command again (`index`, or `build` when `build` refused) |
| a write-ahead log (`index.sqlite-wal`, not empty) left next to the index by another program | as the row above: `was switched to WAL mode ...` | `not usable: ... WAL mode` | reads the log in, switches back, and builds the index again if the two tables no longer agree |
| the schema text on the first page holds bytes that are not UTF-8 | `is damaged (the text of its schema holds bytes that are not UTF-8); run avaloqdoc index` | `not usable: ... is damaged` | warns and builds it again |
| a hard link at the name of its journal | `cannot read the search index: ...-journal has another name (a hard link); remove or rename it` | `not usable: ... has another name` | refuses with the same text |
| a symbolic link or a directory, at the index or at the name of its journal (`index.sqlite-journal`, `-wal`, `-shm`) | `cannot read the search index: ... is a symbolic link or not a file; remove or rename it` | `not usable: ... is a symbolic link or not a file` | refuses: `cannot write the search index: ... is a symbolic link or not a file`; remove or rename what the message names, then run the command again (`index`, or `build`) |
| not readable for this user | `cannot read the search index ...; check the permissions` | `not usable: cannot read the search index` | refuses: `cannot write the search index ...; check the permissions` |
| index file or `output/` read-only | results | `(N pages, ...)` | refuses: `cannot write the search index ... not writable for this user; check the permissions` |
| read-only (the index, its journal or `output/`), and an update was killed | `was left unfinished by an interrupted build, and this user may not repair it ...; run avaloqdoc index as a user who may write the file, its journal and their directory` | `not usable: ... may not repair it` | refuses: `cannot write the search index ...`, naming the journal if that is the file |
| the journal of a killed update is not readable for this user | `cannot read the search index ...: ...-journal, the file SQLite keeps next to it, is not readable for this user; check the permissions of that file` | `not usable: cannot read the search index ...-journal ...` | refuses: `cannot write the search index ...: ...-journal ... is not readable and writable for this user` |

The permission rows have no command: make `output/`, `output/index.sqlite` and, if there is
one, `output/index.sqlite-journal` readable and writable for the user who runs `build` or
`index`, readable for the users who search.

`search` and `status` open the index read-only, with one exception: a journal next to the
index. SQLite cannot read the index before it has undone what the journal records, so the
first `search` or `status` lets it do that, and the file is written to. That is the case
after a killed update (the index is back at its last complete state, with the warning `a
journal lay next to the search index (an interrupted build, or a stray file of that name)
and was rolled back`), after a killed first build (the file shrinks to an empty index, and
the message says to run `index`), and for any other non-empty file that lies at
`index.sqlite-journal`: SQLite takes it for the journal, replays what in it looks like one
and deletes it, with the same warning; an empty file there is left alone. A later command
shows neither the warning nor a trace of it. Where the user may not write (the rows above),
the journal stays and every command says so again.

What the table cannot tell apart: an index of this tool whose SQLite magic (bytes 0 to 15) or
application id (bytes 68 to 71) is damaged looks like someone else's file (move it away, then
`index`); damage elsewhere in the header is `is damaged`, and `index` repairs it. And `status` finds damage to the
full-text data only with SQLite 3.44 or later (`.venv/bin/python -c "import sqlite3;
print(sqlite3.sqlite_version)"` prints the version); with an older SQLite it shows the page
count, a `search` that meets the damage says `is damaged` or finds too little, and `index`
finds and repairs it on every version.

Settings: after changing `search.tokenizer`, run `index`; it notices the change and rebuilds,
and until then `search` uses the index as built and logs a warning. `search.weights`,
`search.limit` and `search.snippet_tokens` apply at the next `search` without a rebuild.

Tuning on site: first note the rates of section 4.3, change one setting, measure again. The
tokenizer choices are in the comment above `search.tokenizer` in the config.

## 5. Scheduling on macOS

```sh
sed "s|/PATH/TO/AvaloqDocPrcs|$PWD|g" scripts/com.techonta.avaloqdoc.plist > ~/Library/LaunchAgents/com.techonta.avaloqdoc.plist
launchctl load ~/Library/LaunchAgents/com.techonta.avaloqdoc.plist
```

The job runs `scripts/run_job.sh` daily at 03:30, which executes `python -m avaloqdoc run` and
appends to `data/logs/job.log`. Edit the plist if the repository moves or a different time is
wanted. The machine must be awake at that time; launchd runs a missed job at the next wake.

03:30 local is evening in Switzerland if the machine is in UTC+8. Around 09:00 local
(02:00 to 03:00 in Switzerland) would put the crawl in Avaloq's night; the shipped plist still
uses 03:30, change `Hour` in it if you prefer that.

To stop it: `launchctl unload ~/Library/LaunchAgents/com.techonta.avaloqdoc.plist`.

## 6. Monitoring

```sh
.venv/bin/python -m avaloqdoc status
tail -f data/logs/avaloqdoc-$(date -u +%Y%m%d).log
```

`status` prints the manifest size, per-root entry counts, section filter, publish stamp,
whether the last crawl completed, and a `search:` line with the number of pages in the search
index and its tokenizer. For that line it checks the index (`PRAGMA quick_check`, under a
second); if the index cannot be used, the line says why and what to run. A root that is in the manifest but no longer in the config is
marked `(not in flare.roots: left out of build)`.

Log lines to know:

| Line | Meaning |
|---|---|
| `Session valid (...)` | Stored cookies still work; no login performed. |
| `Submitting Keycloak credentials for ...` | Session expired; unattended re-login in progress. |
| `Verifying session through the request channel (...)` | After any login check: polling the site with the crawler's request context (redirects not followed) until it answers authenticated. ~1 s when healthy; up to 30 s of "not yet" answers, plus throttle/outage pauses. |
| `Login did not stick (HTTP ... at ... -> ...)` | The browser looked logged in but the request channel kept answering with the login chain for `auth.verify_timeout_s`. Exit 2. Check `auth.auth_host_markers`, then `login` headed. |
| `Site did not answer the session check (...)` / `Time budget exhausted during the session check` | 5xx, throttling, challenge or timeouts while checking the session: not a login problem. Mid-run → resumable stop (`site unavailable`, exit 0); at start-up → exit 1. Rerun later. |
| `Still redirected to the login chain after a re-login; dropping ...` / `Session still valid; ... is denied on its own; dropping it` | One URL (or Flare root) is denied although the session works, e.g. a sub-tree behind another Access policy: dropped/skipped for this run without back-off or re-login cap use, retried next run. |
| `browser error during login: ...` | Playwright failed before the crawler took over (exit 1); try again later. |
| `Pausing 30s before re-login #2` | Second or later unattended re-login this run (sessions end after ~9.5–13 h); paced like a throttle. |
| `Session lost at ...; re-login limit of 5 reached` | `site.max_relogins_per_run` hit; state saved, exit 2. |
| `TOC ...: 97 chunks, 21754 topics` | TOC parsed. |
| `Publish stamp unchanged for ...; skipping` | Nothing republished; root skipped. |
| `[300/40000] changed=.. unchanged=.. resumed=.. queue=.. eta=..min` | Progress every 100 pages. `changed` = new or modified HTML written, `unchanged` = `304` or same hash, `resumed` = skipped by stamp. |
| `HTTP 404 <url>` | Dead link inside the docs; recorded, not fatal. |
| `Signal 2 received; finishing current page, then saving state` | Ctrl+C handled. |
| `Stopping crawl: throttled` | Self-stop (also `errors`, `time budget`); state saved, rerun to resume. |
| `Giving up on <url> after 3 throttle answers` | That page is skipped this run and retried next run. |
| `Crawl done: ... throttled=0 ... complete=True stop_reason=none` | Queue drained; `stop_reason` names any early stop. |

## 7. Exit codes

| Code | Meaning | Action |
|---|---|---|
| 0 | Success. Also after a handled Ctrl+C, a throttle/error self-stop, or `--max-minutes`; check `stop_reason` in the log. | Rerun to resume if incomplete. |
| 1 | Error: config problem, invalid flag, nothing fetched **and** no stop reason, `build` refusing to write (`Nothing to build ...`, `cannot write the index of ...`, `cannot write the search index ...`; section 4), `search` or `index` without what they need (sections 4.2, 4.4), unhandled exception (see log). | Read the message; for `search` it is on stderr. |
| 2 | Authentication needed and could not be done unattended. | Run `python -m avaloqdoc login`. |
| 130 | Interrupted a second time (hard abort). State was saved on the first signal. | Rerun to resume. |

## 8. Troubleshooting

**`Session expired and AVALOQ_USERNAME/AVALOQ_PASSWORD are not set`**
`.env` missing or not loaded. It must sit in the project root; the CLI loads it automatically.

**`Login did not stick (...)` or `re-login limit of N reached` mid-run (exit 2)**
The login chain changed shape, the site keeps answering the request channel with the login
chain, or sessions ended more than `site.max_relogins_per_run` times in one run. Re-run
`login` headed and watch where the browser lands; add any new login-chain URL to
`auth.auth_host_markers`. State was saved before the exit, so `run` resumes.

**`Site did not answer the session check` (exit 1 at start-up, `site unavailable` stop mid-run)**
The site was down, throttling or timing out while the session was being checked. Nothing to
fix on the login side; rerun later (the scheduled job will). A re-login that starts near the
`--max-minutes` deadline can overrun it by a few minutes (browser navigation, Keycloak, the
check); pauses inside the check itself respect the deadline, and even without one the check
waits at most `backoff_max_s` in total for a throttling site. The launchd job allows 20 min
(`ExitTimeOut 1200`) for such a step to finish after SIGTERM.

**`Identity provider rejected login: ...`**
Wrong credentials or the account is locked. Fix `.env`, then `login`.

**`OTP required but AVALOQ_TOTP_SECRET is not set`**
The account gained MFA. Either run `login` headed and type the code, or store the TOTP secret.

**`Timed out waiting for login to finish (stuck at ...)`**
The login flow changed. Run `login` headed to see the page, then update the selectors under
`auth.keycloak` in the config.

**`No Flare TOC script found on ...`**
Avaloq changed the help system or the root URL. Run
`python -m avaloqdoc probe <root url>` to inspect the rendered page; the crawler falls back to
treating that root as a plain seed.

**Pages come out empty or full of navigation**
The topic container changed. `probe <url>` lists the largest containers on the page; adjust
`extract.content_selectors` / `extract.strip_selectors`.

**`Stopped at page limit ... with N URLs still queued`**
Expected with `--max-pages`; the root stays incomplete and the next run continues.

**`Stopping crawl: throttled`**
The site answered `429`/`503` or a Cloudflare challenge `max_throttle_stops` times in a row.
State is saved; the next run resumes. If it repeats, raise `site.delay_seconds`, cap nightly
runs with `--max-minutes`, or move the schedule to Avaloq's night (section 5). If it persists
even at a high delay the account or IP may be blocked: open docs.avaloq.com in a browser.

**`Stopping crawl: errors`**
`max_consecutive_errors` network errors or `5xx` in a row on different URLs: the site or the
network is down. Nothing was evicted; rerun later.

**Crawl hits the site too hard / too slow**
Tune `site.delay_seconds` (default 1.0, keep it at 1 or above) and `site.delay_jitter`. Keep a
single process; do not run two crawls at once, they share the same browser profile and manifest.

**`no search index at ...`, `is empty`, `is damaged`, `is incomplete or from another version`, `was left unfinished`, `was built with a tokenizer ...`, `was switched to WAL mode`, `is not a search index this tool wrote`, `is a symbolic link or not a file`, `cannot read` / `cannot write the search index`**
See the table in section 4.4. `avaloqdoc index` is the answer to `no search index`, `is
empty`, `is damaged`, `is incomplete`, `was built with a tokenizer`, and to `was left
unfinished` and `was switched to WAL mode` unless the message goes on to say why `index`
cannot do it (`this user may not repair it`: file permissions; `cannot be switched back
while another program has it open`: close that program). For `is not a search index this
tool wrote` and `is a symbolic link or not a file`, first move away what the message names,
then run the command it names (`index`, or `build` when `build` refused). `cannot read` and
`cannot write ... check the permissions` are file permissions.

**`the search index ... is damaged (...) and could not be replaced; delete the file, then run avaloqdoc index`**
`index` tried to replace a damaged index and the new one failed the check as well, which
points at the disk rather than at the file. Delete `output/index.sqlite` by hand and run
`index`; if it repeats, check the disk.

**`no page is under the section ...`**
The `--section` name is not a breadcrumb level of any page. The message lists the top-level
sections; deeper names are in the `Path:` line of any search result.

**`this Python's SQLite has no FTS5 full-text module`**
The Python in use was built without FTS5. Use the python.org build (or Homebrew's); check with
`.venv/bin/python -c "import sqlite3; sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)')"`
(it prints nothing if FTS5 is there).

**`the search index ... is in use by another avaloqdoc process`**
A `build` or `index` is writing the index, or another program has the file open and locked.
Wait for it to finish and run the command again. `index --rebuild` says the same and deletes
nothing while that lasts.

**`cannot delete the search index ... no other avaloqdoc process is using the index`**
`index --rebuild`, or the repair of a damaged index, could not delete the old file. On
Windows that happens while any program has the file open: another `search` or `status` that
is still running, an editor, a virus scanner that is reading it at that moment. Close what
has it open, or wait a moment, and run the command again: the old index was not deleted. If
the message comes from `build`, the pages and the `llms.txt` files are already written and
only the index is left; `index` does that. On macOS and Linux the reason is a directory this
user may not write, or a file marked as unchangeable.

**Want to redo everything**
`crawl --force` re-fetches but keeps the cache and output in place. `clean` (section 4.1) wipes
cache, manifest and output so the next `run` starts from nothing; `clean --keep-index` keeps the
llms files and the search index.

## 9. Configuration reference (`config/avaloq.yaml`)

| Key | Default | Notes |
|---|---|---|
| `site.name`, `site.description` | | Used for the `llms.txt` header. |
| `site.base_url` | `https://docs.avaloq.com` | A URL "on site" must start with this. |
| `site.seeds` | `[https://docs.avaloq.com/]` | Extra start URLs for link following; ignored under a section filter. |
| `site.allow` / `site.deny` | see file | Regexes; a URL is crawled only if it matches an allow and no deny. |
| `site.max_pages` | 40000 | Hard cap per run. |
| `site.max_depth` | 12 | Link-following depth from seeds/TOC entries. |
| `site.fetch_mode` | `http` | `http` (cookie GET) or `browser` (render each page). |
| `site.follow_links` | true | Follow in-content links (disabled automatically under a section filter). |
| `site.drop_query` | true | Strip `?...` from URLs (Flare's `?TocPath=`). |
| `site.delay_seconds` | 1.0 | Base sleep after every request; keep >= 1. |
| `site.delay_jitter` | 1.0 | Random extra sleep in `[0, N]` seconds so requests are not evenly spaced. |
| `site.backoff_initial_s` | 30 | First pause after a throttle response; doubles on each consecutive one. |
| `site.backoff_max_s` | 600 | Cap for the backoff, the raised base delay and `Retry-After`. |
| `site.max_throttle_stops` | 5 | Consecutive throttle responses before the run stops itself. |
| `site.max_consecutive_errors` | 10 | Consecutive network errors / `5xx` before the run stops itself. |
| `site.max_run_minutes` | 0 | Wall-clock budget per run; 0 = unlimited. `--max-minutes` overrides. |
| `site.max_relogins_per_run` | 5 | Unattended re-logins allowed per run (≥ 1); the 2nd+ waits `backoff_initial_s` first (clipped to the time budget). |
| `site.wait_until`, `site.render_wait_ms`, `site.page_timeout_ms` | | Playwright load settings for the browser-driven steps. |
| `flare.roots` | 1 URL (`/abs/`) | Webhelp entry pages whose TOC is parsed; a list, each root once. Pages of a root removed from this list drop out of `build`. |
| `flare.sections` | `[]` | Default section filter for scheduled runs. |
| `flare.exclude_sections` | `[PDF Documentation]` | Sections never crawled and never built; matched like `sections`. Must be a list (`["A", "B"]`), not a bare string. A page that the TOC also lists outside these sections is kept. |
| `extract.content_selectors` | `#mc-main-content`, ... | Tried in order; first with enough text wins. |
| `extract.strip_selectors` | | Removed before conversion. |
| `extract.title_selectors` | `#mc-main-content h1`, ... | Page title. |
| `extract.breadcrumb_selector` | | HTML breadcrumbs (empty on this site; TOC path used instead). |
| `extract.min_content_chars` | 50 | Threshold for accepting a container. |
| `auth.profile_dir`, `auth.storage_state` | `data/...` | Session storage. |
| `auth.login_url`, `auth.auth_host_markers` | docs.avaloq.com chain | How "logged in" is detected. Markers default to the three docs.avaloq.com ones when the key is absent or empty (they cannot be disabled). |
| `auth.keycloak.*` | `#username` ... | Form selectors. |
| `auth.*_env` | `AVALOQ_*` | Environment variable names for credentials. |
| `auth.interactive_timeout_s` | 600 | Wait for a human during headed `login`. |
| `auth.verify_timeout_s` | 30 | After any login check, how long "not authenticated" answers from the request channel are tolerated before refusing (transient answers pause without consuming this). |
| `auth.browser_channel` | `""` | `""` bundled Chromium, `chrome` installed Google Chrome. |
| `paths.raw_dir`, `paths.state_file`, `paths.log_dir` | `data/...` | Working files. |
| `output.output_dir`, `output.pages_dir`, `output.page_ext` | `output`, `pages`, `.md` | Layout of the bundle. |
| `output.write_full` | false | Emit `llms-full.txt`. When off, a file left by an earlier build is removed. |
| `output.index_max_entries` | 800 | Most entries one `llms.txt` may hold; a larger index is split by breadcrumb level. 0 = never split. 800 keeps every file under 256 KB. |
| `output.link_base` | `""` | Prefix for links in `llms.txt` (empty = relative). |
| `output.skip_crumbs` | `[Avaloq Documentation, Home]` | Dropped before choosing a section. |
| `output.section_depth` | 1 | Breadcrumb levels used as the section name. |
| `search.index_file` | `index.sqlite` | File name of the search index inside `output_dir`. A plain name with an extension, at most 100 characters: letters, digits, `.`, `-`, `_` only; it starts with a letter, digit or `_`, does not end with `.` or with `output.page_ext`, is not a Windows device name (`con`, `nul`, `com1`, ...), and is not `llms.txt`, `llms-full.txt` or the pages directory. |
| `search.tokenizer` | `porter unicode61 remove_diacritics 2` | FTS5 tokenizer. `porter ...` also matches word forms; `unicode61 remove_diacritics 2` matches words as written; `trigram` matches parts of words, makes the index about 2.3 times larger, matches no query word shorter than three characters, and counts three characters as one token, so `search.snippet_tokens` must be raised with it (the excerpt is otherwise 34 to about 50 characters long; 64 gives about 80). An unknown tokenizer is a config error. A change takes effect at the next `index` or `build`, which rebuilds the index. |
| `search.weights.title`, `.path`, `.body` | 10, 5, 1 | How much a matching word counts in the title, the breadcrumb path and the body. Numbers from 0 to 1000, not all 0. Applied when a query runs: no rebuild. |
| `search.snippet_tokens` | 32 | Length of the excerpt per result, in tokens (1 to 64). With the shipped tokenizer a word is one token and an identifier such as `avq.aml_prn` is three (about 200 characters at 32); with `trigram` a token is three characters. |
| `search.limit` | 20 | Results per query unless `--limit` is given. |

## 10. Development

```sh
.venv/bin/pytest            # offline unit tests
.venv/bin/ruff check .      # lint
.venv/bin/ruff format .     # format
```

Tests never touch the network or a browser. Anything that does goes behind a CLI command.
