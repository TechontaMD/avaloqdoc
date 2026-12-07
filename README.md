# AvaloqDocPrcs

Automatic job that downloads the Avaloq documentation from **docs.avaloq.com** with a valid
Avaloq Community account and converts it to **llms.txt** for use by LLM tools, with a
full-text **search** over the pages (`avaloqdoc search`).

Documentation: [docs/architecture.md](docs/architecture.md) (design, data flow, state schema)
[docs/operations.md](docs/operations.md) (install, run, schedule, monitor, troubleshoot)
and [docs/search-roadmap.md](docs/search-roadmap.md) (search/retrieval plan for the team).

This repository holds the tool only. It contains no Avaloq documentation: no crawled pages,
no page text and no query set written from the pages. Those stay with whoever runs the crawl.

## How it works

1. **Login** — docs.avaloq.com is protected by Cloudflare Access, which delegates to Avaloq's
   Keycloak identity provider. The job drives a real Chromium (Playwright) with a persistent
   profile, so you log in once and the session is reused. When it expires, the job re-submits the
   Keycloak form using credentials from `.env` (and a TOTP secret if your account has MFA).
2. **Crawl** — docs.avaloq.com is MadCap Flare webhelp. For each configured Flare root the job
   renders the entry page once, reads the TOC files (`Data/Tocs/*.js`) to get the complete topic
   list and hierarchy, then fetches topics one at a time over plain HTTP using the browser's
   cookies, with a politeness delay. Pages are revalidated with `If-Modified-Since` (304) and a
   root whose publish stamp has not changed since the last complete crawl is skipped entirely.
   Raw HTML and a manifest (`data/state.json`) live under `data/`.
3. **Build** — each page's main content is extracted, navigation chrome stripped, and converted
   to Markdown. Output:
   - `output/llms.txt` — index (llmstxt.org format: H1, blockquote, H2 sections, `- [title](link): summary`)
   - `output/<section>/llms.txt` — section indexes, written only when one file would exceed
     `output.index_max_entries` (800): the top-level index then links to them, and a section
     that is still too large links to `output/<section>/<sub-section>/llms.txt` in turn
   - `output/pages/**.md` — one file per page, with source URL and fetch date at the top
   - `output/llms-full.txt` — everything concatenated (off by default, `output.write_full`)
   - `output/index.sqlite` — search index over the pages (SQLite FTS5)
4. **Search** — `python -m avaloqdoc search "words, an identifier or a whole question"` ranks
   the pages (BM25, title and breadcrumb path weighted above the body) and prints for each hit
   its title, breadcrumb path, page file and a matching excerpt. `--section NAME` narrows it to
   one part of the documentation. It needs only `output/`: no login, no network.
   `search --eval FILE` measures it with a golden query file of your own
   (format: [docs/operations.md](docs/operations.md), section 4.3).

## Project layout

Paths under `data/` and `output/` are defaults; change them in `config/avaloq.yaml` (`auth:`,
`paths:`, `output:`).

| Directory | Role | In git |
|---|---|---|
| `avaloqdoc/` | The Python package: `config`, `auth`, `flare`, `crawl`, `extract`, `llms`, `search`, `state`, `cli` | yes |
| `config/` | `avaloq.yaml`, every tunable | yes |
| `tests/` | Offline test suite (no network, no browser) | yes |
| `docs/` | `architecture.md`, `operations.md`, `search-roadmap.md` | yes |
| `scripts/` | `setup.sh` (installation and its check), `run_job.sh`, the launchd plist, `measure_corpus.py` (offline corpus measurement) | yes |
| `data/profile/` | Persistent Chromium profile holding the login session. **Secret.** | no |
| `data/raw/` | Cached HTML, one `<sha1(url)>.html` per fetched page | no |
| `data/logs/` | `avaloqdoc-YYYYMMDD.log` per run, `job.log` from the scheduler | no |
| `data/` | `state.json` (manifest: pages, stamps, hashes) and `storage_state.json` (exported cookies) | no |
| `output/` | `llms.txt`, section indexes `<section>/llms.txt`, optional `llms-full.txt`, search index `index.sqlite` | no |
| `output/pages/` | One Markdown file per topic, nested by URL path | no |
| `.venv/`, `.pytest_cache/`, `.ruff_cache/`, `__pycache__/` | Tooling caches | no |
| `~/Library/LaunchAgents/` | Receives the plist copy when scheduling is installed (outside the repo) | n/a |

`clean` removes `data/raw/`, `data/state.json`, `output/pages/`, the llms files and the search
index. It never
touches `data/profile/` or `data/logs/`. A full crawl holds roughly 22.7k raw HTML files and
about 79 MB of Markdown.

## Setup

```sh
bash scripts/setup.sh --with-browser    # venv, packages, Chromium, tests (operations.md, section 1)
cp .env.example .env            # fill in AVALOQ_USERNAME / AVALOQ_PASSWORD
.venv/bin/python -m avaloqdoc login       # opens a browser; finish login (incl. MFA)
```

If `playwright install chromium` stalls or fails (seen 2026-09-14 from Taiwan), either retry with
`PLAYWRIGHT_DOWNLOAD_HOST=https://playwright.download.prss.microsoft.com`, or skip the download and
set `auth.browser_channel: "chrome"` in `config/avaloq.yaml` to drive your installed Google Chrome.

## First real run

```sh
.venv/bin/python -m avaloqdoc run --max-pages 300   # trial: ~5 min, builds output/ from what it got
.venv/bin/python -m avaloqdoc run                   # full crawl: ~22.5k topics, ~12 h the first time
.venv/bin/python -m avaloqdoc status                # manifest summary, per-root publish stamps
```

Sizing: ~1.9 s per topic including the 1 s delay and up to 1 s jitter (0.9 s measured
2026-09-14 at 0.5 s). Later runs finish in about a minute when nothing was republished; after an Avaloq publish everything is re-fetched.
`probe <url>` dumps a page's DOM summary if selectors ever need retuning.

### Crawling only some sections

```sh
.venv/bin/python -m avaloqdoc crawl --section "ABR/S" --section Payments   # TOC breadcrumb names
.venv/bin/python -m avaloqdoc crawl --section "Technology > APIs > AMI Web Services"   # exact path
.venv/bin/python -m avaloqdoc build
```

Or set `flare.sections` in `config/avaloq.yaml` for the scheduled job. Names are matched
case-insensitively against any level of a topic's TOC path (see `## ` headings in `llms.txt` or
`Path:` lines in the pages). Section crawls do not follow in-content links.
`flare.exclude_sections` is the opposite list: sections that are never crawled and never built
(shipped value: `PDF Documentation`).

### Logs, interruption, resume

- Every run logs to stderr and `data/logs/avaloqdoc-YYYYMMDD.log`; a progress line with ETA every
  100 pages, one warning per HTTP error. The launchd job also appends to `data/logs/job.log`.
- Ctrl+C / SIGTERM finishes the current page, saves `data/state.json`, and exits 0. A second signal
  aborts immediately (state is also saved every 200 pages).
- Re-running skips every page already fetched under the site's current publish stamp, so an
  interrupted crawl resumes within about a minute (TOC reload) instead of starting over.
  `--force` re-fetches everything.
- `clean` deletes the HTML cache, manifest and `output/` (login session and logs are kept) so the
  next `run` starts from scratch; `clean --keep-index` keeps the index files (`llms.txt`, the
  section indexes, `llms-full.txt`, the search index).
  `--dry-run` lists the targets, `--yes` skips the confirmation prompt.

### Cleaning up all downloaded docs

```sh
.venv/bin/python -m avaloqdoc clean --dry-run   # list what would be deleted, delete nothing
.venv/bin/python -m avaloqdoc clean             # asks for confirmation, then deletes
.venv/bin/python -m avaloqdoc clean --yes       # no prompt (for scripts)
.venv/bin/python -m avaloqdoc clean --keep-index  # keep the index files as a reference
```

Removes `data/raw/`, `data/state.json`, `data/probe.html`, `output/pages/`, `output/llms.txt`,
the section indexes, `output/llms-full.txt` and the search index `output/index.sqlite`. Keeps `data/profile/` (login session), `data/storage_state.json` and
`data/logs/`. Because the manifest is gone, the next `run` re-fetches everything (~12 h).

## Scheduling (macOS)

```sh
sed "s|/PATH/TO/AvaloqDocPrcs|$PWD|g" scripts/com.techonta.avaloqdoc.plist > ~/Library/LaunchAgents/com.techonta.avaloqdoc.plist
launchctl load ~/Library/LaunchAgents/com.techonta.avaloqdoc.plist
```

Logs go to `data/logs/`. Exit code `2` means the login session expired and could not be renewed
unattended — run `python -m avaloqdoc login` again.

## Configuration

All knobs are in `config/avaloq.yaml`: seeds, allow/deny patterns, page limits, delay,
CSS selectors for content/strip/breadcrumbs, auth selectors, output paths, and the search
tokenizer and ranking weights. Secrets are only
ever read from environment variables / `.env`.

## Terms-of-use check (bulk download of docs.avaloq.com)

Recorded so the basis for crawling can be shown later. **Conclusion: as of the check below, no
public Avaloq term explicitly forbids bulk downloading of the documentation, and none
explicitly permits automated access either.** Re-check and update this section if Avaloq
changes its legal notice or `robots.txt`.

| Item | Value |
|---|---|
| Checked on | 2026-09-24, ≈18:35–18:45 (UTC+8, Taipei) |
| Checked by | project maintainer, using the team's Avaloq Community account (logged-in session) |
| Sources | avaloq.com legal notice; docs.avaloq.com footer links; docs.avaloq.com `robots.txt` |
| Not reviewed | Avaloq Community account terms (login-gated); the customer/partner contract with Avaloq |

### Evidence

1. **docs.avaloq.com has no terms of its own.** The footer of <https://docs.avaloq.com/>
   (rendered with the logged-in session) shows only *Legal note* → <https://avaloq.com/legal-notice>,
   *Privacy* → <https://www.avaloq.com/en/privacy>, *Use of cookies* and *Accessibility*.
   Copyright line: "Copyright © 2026 Avaloq".

2. **Avaloq legal notice** — <https://www.avaloq.com/legal-notice> (public, fetched 2026-09-24).
   Relevant wording, quoted verbatim:
   - Permission to copy: *"Information may (in addition to any technically necessary temporary
     cached copy) be downloaded, printed and reproduced in any form provided the source is
     stated in full."*
   - Reserved uses: *"Any other act or behaviour not explicitly mentioned herein, including
     without limitation the modification, publication or public display of any element or
     content included in the website of Avaloq, requires the prior consent of Avaloq."*
   - No rights transferred: *"The downloading or copying of the website of Avaloq does not
     confer any rights in respect of the software, elements or content of the website of
     Avaloq."*
   - Automated access, robots, crawling, scraping, rate limits and confidentiality are **not
     mentioned** anywhere in the notice.

3. **`robots.txt`** — <https://docs.avaloq.com/robots.txt>, HTTP 200 via the logged-in
   session on 2026-09-24. Full content:

   ```
   User-agent: *
   Disallow: /developer
   Disallow: /api
   Disallow: /xxx
   ```

   `/abs/` (Avaloq Core webhelp) and `/glossary/` are not disallowed; no `Crawl-delay` is set.
   Only `/abs/` is crawled since 2026-09-30 (`/glossary/` repeats `/abs/Glossary/`).

### How the crawler stays within this

- Every generated page records its source URL at the top, and `llms.txt` links back to the
  original, satisfying "provided the source is stated in full".
- The output is for internal team use only. Publishing or publicly displaying it would need
  Avaloq's prior consent under the legal notice; do not put `output/` on a public host.
- The crawler stays inside `robots.txt` (only the `/abs/` root), keeps
  `delay_seconds >= 1` plus jitter, uses a single browser with no parallel fetches, honours
  `Retry-After` / backs off on 429 and 503, and revalidates with `If-Modified-Since`.

### Not reviewed

The Avaloq Community account terms (login-gated) were not reviewed. The contract between the
company and Avaloq is not available to the team and is not part of this check. The check was
closed with that scope on 2026-10-01 (issue #7).
