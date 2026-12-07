# Architecture

`avaloqdoc` is a scheduled job that mirrors the authenticated Avaloq documentation site
(docs.avaloq.com) into an `llms.txt` bundle: an index file plus one Markdown file per topic,
and a full-text search index over those pages.
This document explains how the pieces fit together and why they are built the way they are.
For day-to-day usage see [operations.md](operations.md).

## 1. The site we are crawling

Facts verified on 2026-09-14 with a real Avaloq Community account:

| Aspect | Finding | Consequence |
|---|---|---|
| Access control | Cloudflare Access in front of the site, delegating to Avaloq's Keycloak (OpenID Connect, realm `MDMNoSelfRegRealm`). Login form fields: `#username`, `#password`, submit `#kc-login`. | A real browser is needed once to obtain the Cloudflare session cookie. After that, plain HTTP requests carrying the cookie work. |
| Help system | MadCap Flare HTML5 "side navigation" output. Topic body is `div#mc-main-content`. Breadcrumbs, side navigation and the TOC `<script>` tags are injected by JavaScript and are absent from the static HTML. | Content can be extracted from static HTML. Hierarchy must come from the TOC files, and those are only discoverable by rendering the entry page once. |
| TOC files | `Data/Tocs/<name>.js` holds the tree (node index → chunk number); `Data/Tocs/<name>_Chunk<k>.js` maps node indices to topic path and title. Every file carries a cache-busting `?t=<stamp>` that changes on each publish. | The TOC is the authoritative topic list (~21.7k for Avaloq Core R63) and the stamp tells us whether anything was republished. The standalone `/glossary/` webhelp (~1k topics) repeats `/abs/Glossary/*` of the Core root and is not crawled (section 4). |
| Caching | Topics are served with `Last-Modified`; a conditional `If-Modified-Since` request returns `304`. | Pages can be revalidated cheaply. |
| Non-doc areas | `/open-audit/` is an Angular SPA; `/feedback/`, `/Data/`, `/cdn-cgi/` are not documentation. | Denied by regex. |

## 2. Pipeline

```mermaid
flowchart LR
    subgraph auth [auth.py]
        A1[persistent Chromium profile] --> A2{session valid?}
        A2 -- no --> A3[Keycloak form login]
        A2 -- yes --> A4[export cookies to storage_state.json]
        A3 --> A4
    end
    subgraph crawl [crawl.py + flare.py]
        C1[render each Flare root once,\nfind Data/Tocs/*.js] --> C2[parse tree + chunks\n→ url, title, breadcrumb path]
        C2 --> C3{stamp unchanged\nand last crawl complete?}
        C3 -- yes --> C4[skip root]
        C3 -- no --> C5[BFS queue]
        C5 --> C6[HTTP GET via context cookies\nIf-Modified-Since]
        C6 --> C7[(data/raw/*.html\ndata/state.json)]
    end
    subgraph build [extract.py + llms.py]
        B1[pick #mc-main-content,\nstrip chrome] --> B2[markdownify]
        B2 --> B3[(output/llms.txt\noutput/<section>/llms.txt\noutput/pages/**.md)]
    end
    subgraph find [search.py]
        S1[read the page files:\ntitle, path, body as plain text] --> S2[(output/index.sqlite\nFTS5)]
        S2 --> S3[search: BM25,\ntitle + path + excerpt per hit]
    end
    auth --> crawl --> build --> find
```

`python -m avaloqdoc run` executes crawl then build. Each stage can also be run on its own.
`build` ends by bringing the search index in step with the pages it wrote; `index` does only
that step, from the page files, and `search` queries the result.

### 2.1 Authentication (`avaloqdoc/auth.py`)

- Playwright launches Chromium with a **persistent profile** (`data/profile`). The first login is
  interactive (`login` command, headed browser). Later runs are headless.
- `ensure_logged_in` opens the site and inspects the final URL. If it contains any of the
  `auth.auth_host_markers` we are not logged in; the Keycloak form is filled from
  `AVALOQ_USERNAME` / `AVALOQ_PASSWORD` (from `.env`). An OTP step is answered from
  `AVALOQ_TOTP_SECRET` if set, otherwise it needs a human in a headed browser.
- The Cloudflare Access callback `docs.avaloq.com/cdn-cgi/access/authorized?...` is on the
  docs host but is still part of the login chain (`/cdn-cgi/access/` is a marker): it sets
  the session cookie and redirects.
- **The browser URL is never proof of a session.** Both exits of `ensure_logged_in` (the
  "Session valid" fast path and the post-Keycloak path) call `_verify_session`, which polls
  `context.request.get(login_url, max_redirects=0)` — the same channel the crawler fetches
  with, without following redirects, so the IdP is never touched — and classifies each answer:
  authenticated (2xx, or a 3xx whose `Location` resolves to the docs site) → done; a
  redirect into the login chain or to any other host, 401/403 → not yet ("denied"), poll again
  every `max(delay_seconds, crawler delay, 3)` s and refuse with `AuthError` once
  `auth.verify_timeout_s` (30 s) of denied answers is used up (refuse, never guess); 5xx,
  429/503, a Cloudflare challenge, a timeout → transient: wait `Retry-After` (else
  `backoff_initial_s`); neither the slow poll nor the pause consumes the auth budget, and after
  `site.max_throttle_stops` transients or `backoff_max_s` of transient waiting in total raise
  `SiteUnavailable` — which is *not* a login problem: the crawler stops resumably ("site
  unavailable", exit 0) and the CLI's start-up check exits 1, so nobody is told to `login`
  because the site was down. Nothing sleeps past the crawler's `--max-minutes` deadline.
  After a real login the cookies are saved *before* the check (a human's MFA is never thrown
  away) and again after it (the check may have waited for the cookie). Background: 2026-09-25 06:04 a mid-crawl
  re-login was trusted on the callback URL, the request context retried 174 ms later before
  the cookie landed, and the run died with exit 2.
- Sessions have been observed to end after ~9.5–13 h (nominal JWT 24 h), so a full crawl must
  expect one or two unattended re-logins. The crawler allows `site.max_relogins_per_run`
  (5) per run, pauses `backoff_initial_s` before the 2nd and later ones, and re-logs in
  wherever a redirect can surface: page fetches, opening a Flare root, and TOC file loads
  (`FlareAuthRedirect`). Every `AuthError` leaving the crawler saves the manifest first, and
  the SIGINT/SIGTERM handlers are installed before TOC seeding.
- Cookies are exported to `data/storage_state.json` after every successful check and re-injected
  at start-up. This exists because the Cloudflare session cookie was observed not to survive a
  profile close on its own.
- Unattended login failure raises `AuthError`, which the CLI turns into exit code `2`.

### 2.2 Discovery and fetching (`avaloqdoc/flare.py`, `avaloqdoc/crawl.py`)

1. For each `flare.roots` entry the crawler renders the page with the browser and reads the
   `<script src>` list to find the non-chunk TOC file (`discover_toc`).
2. The TOC root and all chunks are fetched through the browser context's HTTP client
   (`ctx.request`), which shares the login cookies. `parse_toc_root` turns the JavaScript
   `define({...})` module into JSON; `parse_toc_chunk` handles topics that appear at several TOC
   positions (`i:[a,b],t:['x','y']`) and JavaScript string escapes. Titles pass through
   `clean_name`: the TOC contains no-break and zero-width spaces (`Lending &<NBSP>Credit`), which
   are folded to plain text so names compare equal to what a person types (blank spaces and
   line breaks become one space; a fixed list of invisible characters is removed; a character
   that is drawn is never touched). `build_entries` flattens the tree into one entry per URL:
   the first TOC position is the entry, further positions of the same URL are kept in
   `alternates`, each with its place in the tree.
3. The publish stamp check: if the root's `?t=` stamp equals the one stored from the last
   **complete** crawl with the same section filter, the root is skipped entirely.
4. Topics are decided **per URL** (`_seed_flare_roots`). The TOC can list one page at several
   positions and under several spellings (`x.htm`, `x.htm?TocPath=...`, `x.htm#anchor`); all
   positions of a URL are gathered first, in TOC order, and the topic is judged once:
   - it is **excluded** only if every position is under `flare.exclude_sections`
     (matched like `sections`: breadcrumb or title names, or ` > `-separated paths as
     consecutive levels; case-insensitive, both sides folded by `clean_name`);
   - it is **selected** if some position is inside the `sections` filter and not excluded. It
     is queued with metadata `root`, `stamp`, `toc_path`/`toc_title` (the first such
     position) and `toc_alt` (its other positions, if any).
   So neither outcome depends on the order of the TOC or on the spelling of a URL.
   The URLs of excluded topics are recorded on the root (`excluded_urls`) and, once every root
   has been seeded, marked as seen so that a link on another page cannot queue them; a stored
   record of an excluded topic that this root owns gets its TOC fields updated, because the
   page is not fetched again and `build` judges a page by them. When a root is skipped by its
   stamp or its TOC cannot be loaded, the record of the last walk is used, plus every stored
   page of the root whose stored positions are all excluded now. The stamp check of step 3
   stays valid when the exclusion list has only grown since the last complete crawl.
   The root page itself is crawled as the entry page unless its own TOC lists it, in which
   case it is a topic like any other. A root given twice in a `Config` is walked once
   (`load_config` rejects it); a root whose URL is spelled differently than in an earlier run
   reuses that run's record (`state.root_key`).
   Plain `site.seeds` are added when no section filter is active.
5. Per URL:
   - **Resume check**: if the page was already fetched under the current stamp and its raw file
     exists, it is skipped without a request.
   - Otherwise `GET` with `If-Modified-Since` when we have a `last_modified`. `304` keeps the
     stored copy; `200` is hashed and written to `data/raw/<sha1(url)>.html` only if the hash
     changed; `4xx` and non-HTML responses are recorded and skipped.
   - **Throttling**: `429`, `503`, a `cf-mitigated` header, or a Cloudflare challenge body
     (`is_throttled`) puts the URL back at the front of the queue, records nothing, sleeps
     `Retry-After` or an exponential backoff (never past the time budget), and doubles the base
     delay for the rest of the run (capped at `backoff_initial_s`). A URL throttled three times
     is dropped for this run. After `max_throttle_stops` in a row the run stops itself. TOC
     files get the same treatment (`FlareThrottled`). Other `5xx` and network errors drop the
     URL for this run (never evicting a cached copy) and stop the run after
     `max_consecutive_errors` in a row. Every success resets the counters. Any dropped URL
     leaves the root incomplete so the next run retries it.
   - If the response URL is on the auth hosts, an unattended re-login is attempted (verified
     through the request channel, at most `site.max_relogins_per_run` per run; the 2nd and
     later ones pause `backoff_initial_s`). `ensure_logged_in` asks first whether the session
     still works; the cap and the pause belong to a real login and are applied by a hook it
     calls only when a login is needed, with the browser already on the login page. A signal
     or the end of the time budget during the pause cancels the login. If `ensure_logged_in` finds the session still
     valid, or the retry still redirects after a real re-login, that URL — not the session —
     is the problem (e.g. a sub-tree behind another Access policy): it is dropped for this run
     without a back-off, without counting as site distress and without using the re-login
     cap, and retried next run. The same applies to a Flare root or its TOC files (the root is
     skipped this run and not re-queued as a plain page). No re-login is started while the run
     is stopping or out of time budget.
   - In-content links are followed (`site.follow_links`) unless a section filter is active.
   - A politeness sleep of `delay_seconds` plus random `[0, delay_jitter]` follows every page
     request and precedes every TOC chunk fetch. `max_run_minutes` / `--max-minutes` is a wall-clock
     budget checked before each page.
6. `fetch_mode: browser` is available as a fallback that renders every page with Playwright; it
   is not needed for docs.avaloq.com.

Signals: `SIGINT`/`SIGTERM` set a stop flag; the current page finishes, state is saved, exit 0.
A second signal aborts immediately. State is also saved every 200 pages. Throttle, error and
time-budget stops take the same path and set `CrawlStats.stop_reason`.

### 2.3 Extraction and output (`avaloqdoc/extract.py`, `avaloqdoc/llms.py`)

- `extract_document` removes `extract.strip_selectors` from the whole document, then picks the
  first `content_selectors` entry that yields at least `min_content_chars` of text (largest match
  wins), absolutises links and images, drops the duplicate `<h1>`, and converts with
  `markdownify` (ATX headings, `-` bullets). A one-line summary is the first plain paragraph.
- Two conversion rules sit on top of markdownify (`_Converter` in `extract.py`):
  - **Fence language.** A `<pre>` whose own class or whose `<code>` child's class is
    `language-x` / `lang-x` becomes a fence tagged `x` (lower-cased; `yml`, `js`, `ts`, `sh`,
    `shell` folded to `yaml`, `javascript`, `typescript`, `bash`). No tag where markdownify
    joins the fence onto one line with its code, because the tag would read as the first word
    of the code: in a cell of a pipe table, and anywhere below a heading or a `<dt>`
    (`fence_language`).
  - **Tables with multi-line code.** A table in which any cell (also of a nested table) holds a
    `<pre>` of more than one line is written as an HTML skeleton, one `<table>` / `<tr>` /
    `<td>` tag per line with `rowspan`/`colspan` kept (1 to 4 ASCII digits, value above 1),
    and each cell's content as ordinary block Markdown between blank lines. The code stays a
    fenced, tagged block with its line breaks. Everything inside the table is written once:
    rows and cells wherever they sit, the table's captions (before the table), and text or
    elements the source put outside any cell. All other tables remain pipe tables.
  Pages that have neither convert exactly as plain markdownify does (checked on all 20,871
  such pages of the corpus). The one exception is a `colspan` on which markdownify itself
  raises (`²`, thousands of digits): it is removed so that the page converts at all.
- Breadcrumbs from the HTML are used if present; for Flare they are empty, so `build` substitutes
  the TOC path stored in the manifest, folded by `clean_name` (manifests written before
  2026-09-30 hold the unfolded names).
- `build` leaves out pages whose recorded `root` is no longer listed in `flare.roots`
  (compared by `state.root_key`: scheme, host and path without regard to letter case, default
  port, doubled or trailing slashes, query or fragment, so a root spelled differently in the
  config is still the same root). The manifest and `data/raw/` are not touched, so restoring
  a root needs no crawl.
- If the configuration leaves pages out and no page of any Flare root remains, `build` stops
  with an error and does not touch the output: writing would delete nearly every page file
  as stale, and a config that does that is almost certainly a mistake.
- `write_outputs` writes `output/pages/<slug>.md` (slug derived from the URL path, hash suffix
  on collisions, path segments longer than 120 chars shortened with a hash), removes stale `.md` files under `pages/`, writes the index file(s) and,
  only if `output.write_full` is on, `output/llms-full.txt` (a file left by an earlier build is removed when it is off).
- `llms.txt` follows [llmstxt.org](https://llmstxt.org/): `# name`, `> description`, a
  free-text paragraph, then `## <section>` blocks of `- [title](link): summary`. The section is
  the first `output.section_depth` breadcrumb levels after dropping `output.skip_crumbs`; pages
  without breadcrumbs fall back to their first URL path segment.
- **Index size cap** (`plan_indexes`). One `llms.txt` holds at most `output.index_max_entries`
  entries (800, chosen so that no file exceeds the 256 KB a file-read tool accepts; see the
  record's D4 revision). The pages form a tree by breadcrumb level. A level that fits is one file
  listing every page below it. A level that does not fit lists its child sections as
  `- [Name](<dir>/llms.txt): index of N pages` under `## Sections`, plus the pages that sit
  directly at that level, and each child is planned the same way. So a small output is a single
  `llms.txt`, and at full scope the top-level file links to `output/<section>/llms.txt`, which
  for the largest sections link on to `output/<section>/<sub-section>/llms.txt`. Directory names
  are the section names lower-cased with every run of other characters as `-` (`abr-s`,
  `lending-credit`); a clash with a sibling or with the pages directory gets a short hash. A
  section index names its position (`# <site>: Technology > APIs`), links one level up, and
  groups its pages under `## ` headings of the next breadcrumb level. Page links are relative
  (`../pages/...`) unless `output.link_base` is set. A level over the cap with no child sections
  is written whole and logged as a warning. Index files left by an earlier build are removed.
  Directory names never collide (a hash suffix is retried until the name is free), are never
  a Windows device name (`con`, `nul`, `com1`, ...) and do not depend on input order. Pages
  with the same title keep the order in which `build` supplied them, so a single-file index
  of up to 200 entries is byte for byte the format from before the split.
  An index with more than 200 entries (`SEARCH_HINT_ENTRIES`, about what one file read
  returns) says so under its heading and tells the reader to search it for a keyword instead
  of reading it through; each entry is one line so that a search hit is a complete entry.
  An index that lists sections tells the reader not to guess when the section names do not
  settle it, but to search every `llms.txt` below that index for a keyword.
- `build` leaves out a page only if every TOC position stored with it (`toc_path`/`toc_title`
  plus `toc_alt`) is under `flare.exclude_sections`, and shows a page under the first stored
  position that is not. Nothing is deleted from `data/`.
- Safety of the writer. Before anything is written, `check_index_targets` refuses
  (`OutputError`, reported by `build` as an error) if `output/llms.txt` or a section index
  would be written through a symbolic link, into a path component that is not a directory,
  or over a directory. "Stale" files are recognised by what they are on disk (device and
  inode), not by their path string, so a file just written is never deleted on a file system
  that ignores letter case. Only index files this tool wrote count as stale (`index_files`:
  a regular file named `llms.txt` that starts with a heading and a `Generated ...` line, plus
  the top-level file); a directory or another file of that name is left alone, by `build` and
  by `clean`.

### 2.4 Search (`avaloqdoc/search.py`)

Page-level full-text search in one SQLite file, `output/index.sqlite`, using the FTS5 module
that ships with Python's `sqlite3`. No new dependency, no server.

- **Input is the page files, not the crawl data.** `build_index` reads every regular file
  under `output/pages/` that has the header `render_page` writes (`# title`, `Source:`,
  `Fetched:`, optional `Path:`). So `build` indexes exactly what it published, and a laptop
  that only received the output can rebuild the index (`avaloqdoc index`) after a tokenizer
  change. A file without that header is skipped and named in a warning; a symbolic link below
  the pages directory is never read (the pages directory itself may be one, as for `build`).
- **What is indexed.** Three FTS5 columns per page: `title`, `path` (the breadcrumb levels
  joined with ` > `) and `body`. The body is the page's Markdown with two things taken out
  (`plain_text`): link targets (`http(s)://` and a few other schemes), so
  `[text](https://…/Some_Page.htm)` counts as `text` only (a link's title is kept, the alt
  text of an image is kept apart from the words next to it), and the `<table>` / `<tr>` /
  `<td>` lines of a code table. Fenced code is never touched; headings and pipe tables stay
  as written. Links are found in one pass over the brackets (those inside a link's target
  are not looked at), so the time grows with the length of the text whatever it holds. An
  image or a link that shows no text keeps the words around it apart, like one with text. A
  second table, `pages`, holds the file name, the source URL and a hash per page.
- **Incremental.** The hash covers title, URL, path and body, not the `Fetched:` date, so a
  build on another day re-indexes nothing, and when nothing changed the file is not written
  to at all. A changed page is deleted and re-inserted; a page file that is gone is removed.
  A changed `search.tokenizer` (or an index of another schema version) rebuilds everything.
  Everything happens in one transaction: a failure, or a killed process, leaves the last
  complete index. The roadmap asked for the manifest's content hash; that one is of the raw
  HTML, so it would miss a change in `extract.py` and it is not available where only the
  output is. Measured on 19,863 pages: 4 to 7 s, from nothing or when nothing changed alike
  (reading the page files is most of it), up to 20 s at the end of a `build`. A rebuild in
  place (tokenizer change) compacts the file afterwards.
- **Queries.** `match_expression` turns what was typed into an FTS5 query: every word between
  blanks, less surrounding punctuation and a fixed list of stop words, each as a quoted
  string, joined with `OR`. FTS5 tokenises a quoted string with the index's tokenizer, so
  `avq.aml_prn` becomes the phrase `avq aml prn` and matches where the parts stand together.
  Nothing typed is interpreted as FTS5 syntax. A whole question works because BM25 ranks the
  pages that hold the rarer words more often.
- **Ranking.** `bm25()` with a weight per column (`search.weights`, shipped: title 10, path 5,
  body 1), applied at query time, so changing a weight needs no rebuild. Equal scores are
  ordered by file name. An index updated in place answers exactly like one built from
  nothing (tested).
- **Tokenizer.** `search.tokenizer`, shipped `porter unicode61 remove_diacritics 2` (word
  forms match: loop, loops, looping). It is stored in the index; `search` uses the index as
  built and warns if the config says otherwise.
- **Section filter.** `--section` reuses `flare.matches_sections`, the matching of `crawl
  --section`: a plain name is any breadcrumb level or the page title, a ` > ` path is
  consecutive levels, letter case ignored. A name no page is under is an error that lists the
  top-level sections.
- **Results.** Title, breadcrumb path, page file and an excerpt (`snippet()` of the body, the
  matching words in brackets), so a reader can choose a page without opening candidates.
- **Evaluation.** `search --eval FILE` runs a golden query file and prints, per query type, how
  often an expected page is first and among the first five. The query file is written from
  the documentation, so it is not part of this repository (format: operations.md, section
  4.3); the measurements quoted in this document were made with a set of 32 queries
  (15 identifier, 17 concept).
- **States of the index file.** `index_state` classifies what is at the index path without
  opening it as a database: missing, empty, the tool's own (SQLite magic plus application id
  `AVDQ` in the header), the tool's own but switched to WAL mode by another program, someone
  else's, not a regular file, not readable. `sidecar_problem` does the same for the names
  SQLite uses next to the index (`-journal`, `-wal`, `-shm`): a link, a directory or a hard
  link there, or a journal the user may not read. Every command decides from these two answers.
  `tests/test_search_states.py` holds the table of 42 states (killed builds, damage of six
  kinds, permissions, journal names including hard and symbolic links, WAL mode and stray
  `-wal` files, a tokenizer this SQLite lacks, rows or a table removed by another program, a
  writer at work)
  against `search`, `status`, `index`, `index --rebuild`, the check before `build`, and
  `clean`, and does what the message of a refusing `index` asks for to see that `index`
  works then; operations.md 4.4 shows the table to the operator.
- **Safety of the writer.** The index is written only where nothing, an empty file or an
  index of this tool is, never through a symbolic link, also not one in the place of
  SQLite's journal. `build` checks this, and that it may write the index, before it writes
  any page. A new file gets the application id in a transaction of its own before it is
  filled, decided on the open connection after SQLite has rolled back any journal, so a
  build that is killed at any moment leaves a file the next `build` or `index` accepts and
  completes. Before an update the index is checked: `PRAGMA quick_check` for the structure
  of the file and FTS5's `integrity-check` for the full-text data (SQLite asks FTS5 by
  itself only since 3.44). A damaged index of this tool, or one built with a tokenizer that
  this SQLite does not have, is deleted and built again from the pages; one in WAL mode is
  switched back. The write lock is held from before the check to the end of the update.
  `clean` and `index --rebuild` delete the index only if it is the tool's own, `--rebuild`
  only after it has found pages to rebuild from, and neither `--rebuild` nor the repair
  deletes an index that another process holds for writing: the remover takes the write lock
  on the file that carries the name and unlinks it while holding the lock. (On Windows an
  open file cannot be deleted, so there the remover gives up the lock and deletes; Windows
  refuses that as long as any other process has the file open, a running `search` included,
  and the remover then says that it cannot delete the index.) A writer or a
  remover that opened a file which lost its name in the meantime notices it by the inode and
  stops with a message. `index` creates nothing if there are no pages.
- `search` and `status` open the index read-only. They and `index` write no log file, so on
  a laptop with only the output no `data/` directory appears. The one exception to
  read-only is a journal next to the index (left by a build that was killed): SQLite must
  roll it back before the index can be read, and `search` and `status` then open the index
  once for writing to let it do that. An index in WAL mode is not read at all, because
  reading it would create files next to it.

## 3. State on disk

Everything under `data/` and `output/` is git-ignored.

| Path | Purpose |
|---|---|
| `data/profile/` | Chromium profile (persistent context). Contains site data; treat as secret. |
| `data/storage_state.json` | Exported cookies (mode 0600). Deleting it forces a fresh login. |
| `data/raw/<sha1(url)>.html` | Last fetched HTML per URL. |
| `data/state.json` | Crawl manifest, written atomically (temp file + rename). |
| `data/logs/avaloqdoc-YYYYMMDD.log` | Per-day application log. `job.log` is the launchd wrapper's log. |
| `output/` | Generated bundle. Safe to delete; `build` regenerates it from `data/`. |
| `output/index.sqlite` | Search index over `output/pages/` (section 2.4), about 111 MB at full scope. `index` regenerates it from the page files. |

### 3.1 `data/state.json`

```json
{
  "last_run": "2026-09-14T13:52:41+00:00",
  "roots": {
    "https://docs.avaloq.com/abs/ABS_webhelp.htm": {
      "toc_js": "https://docs.avaloq.com/abs/Data/Tocs/ABS_webhelp__R63_.js",
      "stamp": "639247750729509969",
      "entries": 21754,
      "selected": 235,
      "sections": ["abr/s"],
      "exclude": ["pdf documentation"],
      "excluded": 0,
      "excluded_urls": [],
      "checked_at": "2026-09-14T13:52:41+00:00",
      "complete": true
    }
  },
  "pages": {
    "<url>": {
      "final_url": "<url after redirects>",
      "status": 200,
      "hash": "<sha256 of html>",
      "last_modified": "Sat, 12 Sep 2026 01:20:03 GMT",
      "raw_path": "data/raw/<sha1>.html",
      "title": "<h1 or <title>>",
      "root": "<flare root url>",
      "stamp": "<root stamp at fetch time>",
      "toc_title": "<title from TOC>",
      "toc_path": ["ABR/S", "Customization guidelines", "..."],
      "toc_alt": [[["Technology", "..."], "<title at that position>"]],
      "depth": 0,
      "fetched_at": "...",
      "checked_at": "..."
    }
  }
}
```

| Field | Meaning |
|---|---|
| `roots.*.stamp` | `?t=` value of the TOC script when last seen. |
| `roots.*.complete` | The last crawl of this root drained its queue (not stopped by `--max-pages` or a signal). Left untouched when the TOC could not be loaded, so a failed run never hides missing topics. |
| `roots.*.sections` | Normalised section filter used for that crawl; a different filter invalidates the skip. |
| `roots.*.exclude`, `roots.*.excluded`, `roots.*.excluded_urls` | Normalised `flare.exclude_sections` of that crawl, how many topics (URLs) it left out, and which. The skip stays valid while the configured list contains this one; the URLs keep a link from queuing an excluded topic when the TOC is not walked. |
| `pages.*.toc_alt` | Further TOC positions of the same page as `[ancestor titles, title]` pairs; absent when the TOC lists the page once. A page is excluded only if `toc_path` and every `toc_alt` position are excluded. |
| `pages.*.stamp` | Root stamp under which the page was fetched. Equal to the current stamp → skipped on rerun. |
| `pages.*.last_modified` | Sent back as `If-Modified-Since`. |
| `pages.*.hash` | Detects unchanged bodies on `200` so raw files are not rewritten. |
| `pages.*.toc_path` | Ancestor titles from the TOC; becomes `Path:` in the page and the `## ` section in the index. `?` marks a TOC node without a topic. |

## 4. Design decisions

| Decision | Alternative rejected | Reason |
|---|---|---|
| Separate `crawl` and `build` stages | One pass that fetches and converts | Fetching is expensive (login, ~12 h for a full crawl); conversion is cheap (seconds to minutes) and needs no network. Changing selectors or the output format only requires rerunning `build` from `data/raw`, and `output/` can be deleted and regenerated at any time. |
| Fetch topics over HTTP with the browser's cookies | Render every page with Playwright | ~0.4 s vs ~3 s per page; static HTML already contains the full topic body. The browser is only used for login and for rendering each root once. |
| Seed from the Flare TOC | Link crawling only | Side navigation is injected by JS, so static links reach only a fraction of the site. The TOC also supplies the hierarchy. Link following is kept as a supplement. |
| Skip roots by publish stamp | Always revalidate every page | 22k conditional requests still take ~5 h; the stamp turns a quiet night into a one-minute run. |
| Per-page stamp for resume | Rely on `304` alone | A `304` still costs a request plus delay; the stamp lets an interrupted crawl restart in seconds. |
| Persist cookies via `storage_state` | Trust the persistent profile | The Cloudflare cookie was observed to be lost on profile close. |
| Regex allow/deny plus explicit Flare roots | Crawl everything under the host | Keeps the SPA, feedback and runtime files out and makes the scope auditable in one YAML file. |
| Per-page Markdown + index rather than only `llms-full.txt` | Single file | Consumers can load one topic at a time; `llms-full.txt` (optional) is ~24k pages concatenated. |
| HTML skeleton with Markdown cells for tables that hold multi-line code | Pipe table; whole table as raw HTML; code moved below the table | A pipe row is one line, so 950 code blocks lost their line breaks. Raw HTML would turn `<`, `>`, `&` in SQL into entities. Moving code away from its row needs invented labels. |
| One Flare root (`/abs/`), `/glossary/` denied | Crawl both roots | The glossary root repeats `/abs/Glossary/*` page for page and its letter-level TOC produced 24 one-letter sections. |
| Exclude the "PDF Documentation" section at crawl and at build | Keep it; fix its tables; deny by URL | 1,894 stub pages that only link PDF copies of topics already crawled. Excluding by TOC section states the intent and covers the four pages outside `/abs/PDF/`. Record D0. |
| Split the index by breadcrumb level above 800 entries | One 5 MB index; one file per top-level section regardless of size; fixed-size alphabetical chunks; a cap of 200 so each file is one read | No file may exceed the 256 KB a file-read tool accepts. Splitting only where needed keeps small outputs a single file and follows the hierarchy a reader already navigates by. A cap of 200 would need 731 files up to six levels deep; a weaker model loses more by walking levels than by searching a long file. Record D4 and its revision. |
| `llms-full.txt` off by default | Keep writing it | ~80 MB at full scope; no tool can load it, and search (Phase 2) reads the pages. Record D5. |
| Search index built from the page files | Built from the `Document` objects inside `build` | The output is what is distributed. An index made from it can be rebuilt where only the output is (tokenizer change on a company laptop) and cannot differ from the pages it points to. |
| One `OR` query over all words, ranked by BM25 | All words required (`AND`); raw FTS5 syntax for the user | A question of ten words almost never has all ten on one page, and a weaker model will not write FTS5 syntax. Rare words dominate the score, so an identifier still wins. |
| Porter stemming, title 10 / path 5 / body 1 | Exact words (`unicode61`); trigram; equal weights | Measured on the 32 golden queries: best top-5 rate on a plateau of weights; trigram was worse and 2.3 times the size. The weights were chosen on the same queries they are reported on, so only the coarse choice is supported. All of it is configuration. |
| Fold invisible characters in TOC names | Use the names as published | `--section "Lending & Credit"` matched nothing because the TOC has a no-break space there. |

## 5. Sizing (measured)

| Quantity | Value |
|---|---|
| Topics in Avaloq Core R63 TOC | 21,754 |
| Topics in the standalone glossary TOC (not crawled since 2026-09-30) | 1,010 |
| Fetch cost per topic | ~0.4 s request + 1 s delay + 0..1 s jitter |
| First full crawl | ~12 h at the default delay (~6 h was measured at 0.5 s, no jitter) |
| Rerun with nothing republished | ~1 min (TOC reload only) |
| Rerun after an Avaloq publish | full crawl again (all `Last-Modified` values change) |
| Interrupted crawl restart | ~1 min plus the remaining pages |
| Search index, 19,863 pages | 111 MB; 4 to 7 s to build from nothing or to find nothing changed, up to 20 s at the end of a `build` |
| One `search` | ~0.2 s including Python start-up |

## 6. Components

The project is divided into six components. Four exist; two are planned. Issues carry the
component's label on GitHub.

| # | Component | Responsibility | Modules | Reads → writes | Label |
|---|---|---|---|---|---|
| 1 | Crawler engine | Login, finding every page, fetching the raw HTML, resume, rate limits | `auth.py`, `flare.py`, `crawl.py`, `state.py` | the site → `data/` (raw HTML, `state.json`) | `component:crawler-engine` |
| 2 | Builder | Main-content selection, Markdown conversion, `llms.txt` index files | `extract.py`, `llms.py` | `data/` → `output/pages/`, `output/**/llms.txt` | `component:builder` |
| 3 | Search | FTS5 index, query building, ranking, golden-query evaluation | `search.py` | `output/pages/` → `output/index.sqlite` | `component:search` |
| 4 | CLI and operations | Sub-commands, configuration, logging, exit codes, `status`, `clean` | `cli.py`, `config.py`, `clean.py`, `config/avaloq.yaml` | runs components 1 to 3 | `component:cli-ops` |
| 5 | Distribution (planned) | Packing `output/` and delivering it to the team: `bundle`, `fetch` | none yet | `output/` → an archive, and back | `component:distribution` |
| 6 | Agent interface (planned, except the CLAUDE.md section) | How an LLM agent uses the search: the usage section in `CLAUDE.md` (repeated in `GEMINI.md` for Gemini CLI), the MCP server, the usage record | `CLAUDE.md`, `GEMINI.md`; no module yet | calls component 3 | `component:agent-interface` |

Components 1 to 3 meet only through files on disk: the crawler engine writes `data/`, the
builder reads `data/` and writes `output/`, search reads only `output/pages/`. That is why
`index` and `search` work where only the output is.

The crawler engine has three parts, tied to different things:

| Part | Module | Tied to |
|---|---|---|
| Authentication | `auth.py` | the login chain of docs.avaloq.com (Cloudflare Access → Keycloak). Selectors and host markers are configuration, the flow is code. |
| Discovery | `flare.py` | MadCap Flare, the documentation tool: its TOC files give the topic list and the hierarchy. |
| Fetching | `crawl.py`, `state.py` | neither: queue, conditional requests, resume, backoff, signal handling. It reads Flare's publish stamp to decide what to skip. |

Where the code crosses these lines today:

- `search.py` imports section matching (`normalize_sections`, `matches_sections`, `TocEntry`,
  `FlareError`) from `flare.py`, so that `search --section` follows the same rule as
  `crawl --section`.
- `build` (in `cli.py`) uses `flare.py` for the section and scope rules when it decides which
  pages to leave out.
- `clean.py` imports from `llms.py` and `search.py` to recognise the files the tool wrote.

The builder contains no site-specific code: the content selector (`#mc-main-content`) and the
stripped elements are configuration (`extract:` in the YAML).

## 7. Module map

| File | Responsibility |
|---|---|
| `avaloqdoc/cli.py` | Sub-commands `login`, `probe`, `crawl`, `build`, `run`, `index`, `search`, `status`, `clean`; logging; exit codes. |
| `avaloqdoc/clean.py` | `clean` targets (cache, manifest, output; never the login session) and deletion. |
| `avaloqdoc/config.py` | `config/avaloq.yaml` → frozen dataclasses with validation. |
| `avaloqdoc/auth.py` | Browser context, cookie export/restore, Cloudflare → Keycloak login. |
| `avaloqdoc/flare.py` | TOC discovery and parsing, section matching. |
| `avaloqdoc/crawl.py` | Queue, resume/skip logic, HTTP and browser fetchers, signal handling. |
| `avaloqdoc/extract.py` | HTML → Markdown for one page. |
| `avaloqdoc/llms.py` | Slugs, sections, index planning and size cap, `llms.txt` files, page files, `llms-full.txt`. |
| `avaloqdoc/search.py` | Search index (SQLite FTS5) built from the page files, query building, ranking, section filter, golden-query evaluation. |
| `avaloqdoc/state.py` | Manifest load/save. |
| `scripts/setup.sh` | Installation on a machine and its check: Python version, `.venv`, packages, offline tests, search index; a short report (operations.md, section 1). |
| `scripts/run_job.sh`, `scripts/com.techonta.avaloqdoc.plist` | Scheduled entry point on macOS. |
| `tests/` | Offline unit tests (no network, no browser). |
