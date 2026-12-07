"""Command-line entry point: login, probe, crawl, build, run, index, search, status, clean."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, TextIO

from avaloqdoc.config import DEFAULT_CONFIG_PATH, Config, ConfigError, load_config

if TYPE_CHECKING:
    from avaloqdoc.search import IndexStats

log = logging.getLogger("avaloqdoc")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUTH = 2


class _LogFile(logging.FileHandler):
    """The log file: UTF-8 (page titles hold characters a Windows code page cannot write) and
    LF line ends on every system. `logging.FileHandler` opens its file without `newline`, so
    on Windows every line would end with CR LF."""

    def _open(self) -> TextIO:
        return open(
            self.baseFilename, self.mode, encoding="utf-8", errors=self.errors, newline="\n"
        )


def _setup_logging(cfg: Config | None, verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if cfg is not None:
        cfg.paths.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d")
        handlers.append(_LogFile(cfg.paths.log_dir / f"avaloqdoc-{stamp}.log", encoding="utf-8"))
    logging.basicConfig(level=level, format=fmt, handlers=handlers, force=True)
    logging.getLogger("playwright").setLevel(logging.WARNING)


def _load_env(root: Path) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - optional
        return
    load_dotenv(root / ".env", override=False)


def cmd_login(cfg: Config, args: argparse.Namespace) -> int:
    from playwright.sync_api import Error as PlaywrightError

    from avaloqdoc.auth import (
        AuthError,
        SiteUnavailable,
        browser_context,
        ensure_logged_in,
        save_session,
    )

    with browser_context(cfg, headless=args.headless) as ctx:
        page = ctx.new_page()
        try:
            ensure_logged_in(page, cfg, interactive=not args.headless)
        except AuthError as exc:
            log.error("%s", exc)
            return EXIT_AUTH
        except SiteUnavailable as exc:
            log.error("%s", exc)
            return EXIT_ERROR
        except PlaywrightError as exc:
            log.error("browser error during login: %s", str(exc).splitlines()[0])
            return EXIT_ERROR
        save_session(ctx, cfg)
        log.info("Session stored in %s", cfg.auth.storage_state)
    return EXIT_OK


def cmd_probe(cfg: Config, args: argparse.Namespace) -> int:
    """Inspect one page after login: final URL, title, candidate containers, links."""
    from bs4 import BeautifulSoup
    from playwright.sync_api import Error as PlaywrightError

    from avaloqdoc.auth import AuthError, SiteUnavailable, browser_context, ensure_logged_in
    from avaloqdoc.crawl import extract_links

    with browser_context(cfg, headless=not args.headed) as ctx:
        page = ctx.new_page()
        try:
            ensure_logged_in(page, cfg, interactive=args.headed)
        except AuthError as exc:
            log.error("%s", exc)
            return EXIT_AUTH
        except SiteUnavailable as exc:
            log.error("%s", exc)
            return EXIT_ERROR
        except PlaywrightError as exc:
            log.error("browser error during login: %s", str(exc).splitlines()[0])
            return EXIT_ERROR
        page.goto(args.url, wait_until=cfg.site.wait_until)
        page.wait_for_timeout(cfg.site.render_wait_ms)
        html = page.content()
        final_url = page.url

    dump = cfg.paths.raw_dir.parent / "probe.html"
    dump.parent.mkdir(parents=True, exist_ok=True)
    dump.write_text(html, encoding="utf-8", newline="\n")

    soup = BeautifulSoup(html, "lxml")
    print(f"final_url: {final_url}")
    print(f"title:     {soup.title.get_text(strip=True) if soup.title else ''}")
    print(f"saved:     {dump}")
    print("\nLargest containers (tag#id.class → own-text chars):")
    scored = []
    for el in soup.find_all(["main", "article", "section", "div"]):
        n = len(el.get_text(" ", strip=True))
        if n < cfg.extract.min_content_chars:
            continue
        ident = el.name
        if el.get("id"):
            ident += f"#{el['id']}"
        classes = el.get("class") or []
        if classes:
            ident += "." + ".".join(classes[:3])
        scored.append((n, ident))
    for n, ident in sorted(scored, reverse=True)[:15]:
        print(f"  {n:>8}  {ident}")
    links = extract_links(html, final_url, cfg)
    print(f"\nAllowed links on page: {len(links)}")
    for link in links[:25]:
        print(f"  {link}")
    return EXIT_OK


def cmd_crawl(cfg: Config, args: argparse.Namespace) -> int:
    from playwright.sync_api import Error as PlaywrightError

    from avaloqdoc.auth import AuthError, SiteUnavailable, browser_context, ensure_logged_in
    from avaloqdoc.crawl import Crawler
    from avaloqdoc.flare import FlareError, normalize_sections
    from avaloqdoc.state import State

    try:  # validate the section filters before opening a browser
        normalize_sections(args.section or cfg.flare.sections)
        normalize_sections(cfg.flare.exclude_sections)
    except FlareError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if args.max_minutes is not None and args.max_minutes < 0:
        log.error("--max-minutes must be >= 0 (0 = unlimited)")
        return EXIT_ERROR
    state = State.load(cfg.paths.state_file)
    try:
        with browser_context(cfg, headless=not args.headed) as ctx:
            page = ctx.new_page()
            ensure_logged_in(page, cfg, interactive=args.headed)
            crawler = Crawler(cfg, ctx, page, state)
            stats = crawler.run(
                max_pages=args.max_pages,
                force=args.force,
                sections=args.section or None,
                max_minutes=args.max_minutes,
            )
    except AuthError as exc:
        log.error("%s", exc)
        return EXIT_AUTH
    except SiteUnavailable as exc:  # the start-up session check could not be answered
        log.error("%s; nothing crawled, try again later", exc)
        return EXIT_ERROR
    except PlaywrightError as exc:  # browser trouble before the crawler took over
        log.error("browser error during login: %s; try again later", str(exc).splitlines()[0])
        return EXIT_ERROR
    log.info(
        "Crawl done: fetched=%d changed=%d unchanged=%d resumed=%d skipped=%d errors=%d "
        "throttled=%d roots_skipped=%d complete=%s stop_reason=%s",
        stats.fetched,
        stats.changed,
        stats.unchanged,
        stats.resumed,
        stats.skipped,
        stats.errors,
        stats.throttled,
        stats.roots_skipped,
        stats.complete,
        stats.stop_reason or "none",
    )
    if stats.stop_reason:  # graceful self-stop (signal, throttled, errors, time budget): resumable
        return EXIT_OK
    if stats.fetched == 0 and stats.roots_skipped == 0 and stats.resumed == 0:
        return EXIT_ERROR
    return EXIT_OK


def cmd_build(cfg: Config, args: argparse.Namespace) -> int:
    from avaloqdoc.extract import extract_document
    from avaloqdoc.flare import (
        FlareError,
        clean_name,
        first_wanted,
        normalize_sections,
        stored_positions,
    )
    from avaloqdoc.llms import OutputError, write_outputs
    from avaloqdoc.search import SearchError, build_index, check_index_target
    from avaloqdoc.state import State, in_configured_scope

    try:
        excluded = normalize_sections(cfg.flare.exclude_sections)
    except FlareError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    state = State.load(cfg.paths.state_file)
    if not state.pages:
        log.error("No crawl state at %s — run `crawl` first", cfg.paths.state_file)
        return EXIT_ERROR

    # Whatever would keep the index from being updated afterwards is found out now, before the
    # minutes of conversion, and once more right before the pages are written (the state can
    # change in those minutes). A refusal says to run `build` again: nothing was written.
    def index_target_is_ours() -> None:
        check_index_target(cfg.output, cfg.search, command="build")

    try:
        index_target_is_ours()
    except (OutputError, SearchError) as exc:
        log.error("%s", exc)
        return EXIT_ERROR

    docs = []
    seen_final: set[str] = set()
    out_of_scope = 0
    in_excluded = 0
    rooted = 0  # pages in the manifest that were seeded from a Flare root
    rooted_kept = 0  # ... of which end up in the output
    for url, entry in sorted(state.pages.items()):
        raw_rel = entry.get("raw_path")
        if not raw_rel:
            continue
        rooted += 1 if entry.get("root") else 0
        if not in_configured_scope(entry, cfg.flare.roots):
            out_of_scope += 1
            continue
        # A topic can be listed at several TOC positions. It is left out only if every one
        # of them is excluded, and it is shown under the first one that is not.
        position = first_wanted(stored_positions(entry), excluded)
        if position is None:
            in_excluded += 1
            continue
        toc_path, toc_title = position
        final_url = entry.get("final_url") or url
        if final_url in seen_final:
            continue
        raw = cfg.root / raw_rel
        if not raw.exists():
            log.warning("raw file missing for %s", url)
            continue
        doc = extract_document(raw.read_text(encoding="utf-8"), final_url, cfg.extract)
        if doc.is_empty:
            log.debug("empty after extraction: %s", url)
            continue
        if not doc.breadcrumbs and toc_path:
            doc.breadcrumbs = list(toc_path)
        # Manifests written before 2026-09-30 hold the TOC names unfolded.
        doc.breadcrumbs = [c for c in (clean_name(c) for c in doc.breadcrumbs) if c]
        if doc.title == final_url and toc_title:
            doc.title = clean_name(toc_title) or final_url
        seen_final.add(final_url)
        docs.append(doc)
        rooted_kept += 1 if entry.get("root") else 0
    if out_of_scope:
        log.info("Left out %d pages from roots no longer in flare.roots", out_of_scope)
    if in_excluded:
        log.info("Left out %d pages in excluded sections %s", in_excluded, excluded)
    if (out_of_scope or in_excluded) and (not docs or (rooted and not rooted_kept)):
        # Writing now would delete (nearly) every page file as stale. A configuration that
        # leaves out every page of every Flare root is far more likely a mistake than an
        # intention. Pages without a root (the site seed page) do not make it a build.
        log.error(
            "Nothing to build: the configuration leaves out every page of every Flare root "
            "(%d from roots not in flare.roots, %d in flare.exclude_sections). Output left "
            "untouched; check flare.roots and flare.exclude_sections in the config",
            out_of_scope,
            in_excluded,
        )
        return EXIT_ERROR

    when = (state.last_run or datetime.now(UTC).isoformat(timespec="seconds"))[:10]
    try:
        index_target_is_ours()
        index = write_outputs(
            docs, cfg.output, name=cfg.site.name, description=cfg.site.description, when=when
        )
        stats = build_index(cfg.output, cfg.search, allow_empty=True)
    except (OutputError, SearchError) as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    _log_index_stats(cfg, stats)
    print(index)
    return EXIT_OK


def _log_index_stats(cfg: Config, stats: IndexStats) -> None:
    log.info(
        "Search index %s: %d pages (%d added, %d updated, %d removed, %d unchanged)%s",
        cfg.output.output_dir / cfg.search.index_file,
        stats.pages,
        stats.added,
        stats.updated,
        stats.removed,
        stats.unchanged,
        ", built anew" if stats.rebuilt else "",
    )
    if stats.skipped:
        log.warning(
            "%d files under %s are not pages this tool wrote and are not in the search "
            "index, for example %s",
            len(stats.skipped),
            cfg.output.output_dir / cfg.output.pages_dir,
            ", ".join(stats.skipped[:3]),
        )


def cmd_index(cfg: Config, args: argparse.Namespace) -> int:
    """Bring the search index in step with the page files in output/. Needs no crawl data."""
    from avaloqdoc.llms import OutputError
    from avaloqdoc.search import SearchError, build_index

    try:
        stats = build_index(cfg.output, cfg.search, rebuild=args.rebuild)
    except (OutputError, SearchError) as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if stats.replaced:
        log.info("Removed the old search index and built it again from the page files")
    _log_index_stats(cfg, stats)
    print(cfg.output.output_dir / cfg.search.index_file)
    return EXIT_OK


def cmd_search(cfg: Config, args: argparse.Namespace) -> int:
    """Search the built pages, or measure the search with a golden query file (`--eval`)."""
    import json

    from avaloqdoc.search import (
        SearchError,
        SearchIndex,
        eval_report,
        evaluate,
        format_result,
        load_golden,
    )

    # Titles and excerpts hold characters a Windows console code page cannot encode, and the
    # reader of this output is usually a program: always UTF-8.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    query = " ".join(args.query)
    evaluating = args.eval is not None
    if evaluating and not args.eval.strip():
        log.error("--eval needs the path of a golden query file")
        return EXIT_ERROR
    if evaluating and (args.query or args.section or args.limit is not None or args.json):
        log.error(
            "--eval FILE runs the queries of FILE and takes no query, --section, --limit or "
            "--json (a section is set per query inside FILE)"
        )
        return EXIT_ERROR
    if not evaluating and not query.strip():
        log.error('nothing to search for; usage: avaloqdoc search "words or a question"')
        return EXIT_ERROR
    try:
        with SearchIndex(cfg.output, cfg.search) as index:
            if evaluating:
                rows = evaluate(index, load_golden(Path(args.eval)))
                print(eval_report(rows, index.page_count()))
                return EXIT_OK
            result = index.search(query, args.section or (), args.limit)
    except SearchError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if args.json:
        payload = {
            "query": result.query,
            "sections": result.sections,
            "output_dir": str(cfg.output.output_dir),
            "total": result.total,
            "results": [hit.as_dict() for hit in result.hits],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    else:
        print(format_result(result, cfg.output.output_dir))
    return EXIT_OK


def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    rc = cmd_crawl(cfg, args)
    if rc != EXIT_OK:
        return rc
    return cmd_build(cfg, args)


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    from avaloqdoc.search import describe_index
    from avaloqdoc.state import State, root_key

    state = State.load(cfg.paths.state_file)
    with_raw = sum(1 for e in state.pages.values() if e.get("raw_path"))
    print(f"config:    {args.config}")
    print(f"state:     {cfg.paths.state_file}")
    print(f"last_run:  {state.last_run}")
    print(f"pages:     {len(state.pages)} tracked, {with_raw} with HTML")
    for root, info in state.roots.items():
        print(
            f"root:      {root} entries={info.get('entries')} selected={info.get('selected')} "
            f"sections={info.get('sections') or 'all'} stamp={info.get('stamp')} "
            f"complete={info.get('complete')}"
            + (
                f" exclude={info['exclude']} ({info.get('excluded')} topics)"
                if info.get("exclude")
                else ""
            )
            + (
                ""
                if root_key(root) in {root_key(r) for r in cfg.flare.roots}
                else " (not in flare.roots: left out of build)"
            )
        )
    profile_state = "exists" if cfg.auth.profile_dir.exists() else "missing — run login"
    print(f"profile:   {cfg.auth.profile_dir} ({profile_state})")
    session_state = "exists" if cfg.auth.storage_state.exists() else "missing — run login"
    print(f"session:   {cfg.auth.storage_state} ({session_state})")
    print(f"output:    {cfg.output.output_dir / 'llms.txt'}")
    print(f"search:    {describe_index(cfg.output, cfg.search)}")
    return EXIT_OK


def shown_from(root: PurePath, path: PurePath) -> str:
    """A path inside the project is shown from its root, with forward slashes on every
    system: the list reads the same on Windows as in the documents (`data/raw/`)."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def cmd_clean(cfg: Config, args: argparse.Namespace) -> int:
    """Delete crawl cache, manifest and generated output; keep the login session."""
    from avaloqdoc.clean import clean_targets, left_in_place, remove

    try:
        targets = clean_targets(cfg, keep_index=args.keep_index)
    except ValueError as exc:
        log.error("%s", exc)
        return EXIT_ERROR
    if not targets:
        print("nothing to clean")
        return EXIT_OK

    verb = "would remove" if args.dry_run else "will remove"
    kept = "keeping" if args.keep_index else "including"
    print(f"{verb} ({kept} llms.txt / llms-full.txt / search index):")

    def shown(path: Path) -> str:
        return shown_from(cfg.root, path)

    for path in targets:
        print(f"  {shown(path)}{'/' if path.is_dir() else ''}")
    for path, reason in left_in_place(cfg, keep_index=args.keep_index):
        print(f"left alone: {shown(path)} ({reason})")
    if args.dry_run:
        return EXIT_OK

    if not args.yes:
        if not sys.stdin.isatty():
            log.error("refusing to delete without --yes when not running interactively")
            return EXIT_ERROR
        answer = input("proceed? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("aborted")
            return EXIT_ERROR

    try:
        removed = remove(targets, prune_under=cfg.output.output_dir)
    except OSError as exc:  # no permission, or (Windows) a file another process has open
        log.error("could not delete everything: %s; correct that and run `clean` again", exc)
        return EXIT_ERROR
    print(f"removed {removed} item(s); next `run` will re-fetch everything")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="avaloqdoc", description=__doc__)
    p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="YAML config path")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("login", help="open a browser, log in once, persist the session")
    s.add_argument("--headless", action="store_true", help="unattended (needs env credentials)")
    s.set_defaults(fn=cmd_login)

    s = sub.add_parser("probe", help="inspect one page to tune selectors")
    s.add_argument("url")
    s.add_argument("--headed", action="store_true")
    s.set_defaults(fn=cmd_probe)

    for name, fn, help_ in (
        ("crawl", cmd_crawl, "fetch pages into data/raw + state.json"),
        ("run", cmd_run, "crawl then build (the scheduled job)"),
    ):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--max-pages", type=int, default=None)
        s.add_argument(
            "--max-minutes",
            type=float,
            default=None,
            metavar="N",
            help="stop after N minutes and save state (resumable); overrides site.max_run_minutes",
        )
        s.add_argument("--headed", action="store_true", help="show the browser")
        s.add_argument(
            "--force",
            action="store_true",
            help="re-fetch everything, ignoring publish stamps and resume data",
        )
        s.add_argument(
            "--section",
            action="append",
            metavar="NAME",
            help=(
                "only TOC topics under this breadcrumb name (repeatable), e.g. --section Payments; "
                'use " > " for an exact path, e.g. --section "Technology > APIs > AMI Web Services"'
            ),
        )
        s.set_defaults(fn=fn)

    s = sub.add_parser(
        "build", help="convert crawled HTML to llms.txt + pages/ and update the search index"
    )
    s.set_defaults(fn=cmd_build)

    s = sub.add_parser(
        "index",
        help="update the search index from the page files in output/ (no crawl data needed)",
    )
    s.add_argument(
        "--rebuild",
        action="store_true",
        help="delete the existing search index first and build it from nothing",
    )
    s.set_defaults(fn=cmd_index)

    s = sub.add_parser(
        "search",
        help="find documentation pages: title, breadcrumb path, file and a matching excerpt",
    )
    s.add_argument("query", nargs="*", help="words, an identifier, or a whole question")
    s.add_argument(
        "--section",
        action="append",
        metavar="NAME",
        help=(
            "only pages under this breadcrumb name (repeatable), e.g. --section Payments; "
            'use " > " for a path, e.g. --section "Technology > APIs"'
        ),
    )
    s.add_argument("--limit", type=int, default=None, metavar="N", help="results to show")
    s.add_argument("--json", action="store_true", help="print the results as JSON")
    s.add_argument(
        "--eval",
        metavar="FILE",
        help=(
            "run the golden queries in FILE (format: docs/operations.md, 4.3) and print how often "
            "the expected page is first or in the first five, per query type"
        ),
    )
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("status", help="show the manifest summary and the state of the search index")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser(
        "clean",
        help="delete data/raw, state.json and output/ so the next run starts over (login is kept)",
    )
    s.add_argument(
        "--keep-index",
        action="store_true",
        help=(
            "keep output/llms.txt, llms-full.txt and the search index; delete only cache, "
            "state and pages/"
        ),
    )
    s.add_argument(
        "--dry-run", action="store_true", help="list what would be deleted, delete nothing"
    )
    s.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    s.set_defaults(fn=cmd_clean)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        _setup_logging(None, args.verbose)
        log.error("config: %s", exc)
        return EXIT_ERROR
    # `search`, `status` and `index` work where only the output is: no log file, so that they
    # create no data/ directory there; nor does a `clean --dry-run`, which changes nothing.
    # `build`, a real `clean` and the crawl commands log to data/logs/.
    quiet = args.cmd in {"search", "status", "index"} or (args.cmd == "clean" and args.dry_run)
    _setup_logging(None if quiet else cfg, args.verbose)
    _load_env(cfg.root)
    # A path with characters the console code page lacks must not end a command in a traceback.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        return int(args.fn(cfg, args))
    except KeyboardInterrupt:
        log.warning("interrupted")
        return 130
    except Exception:
        log.exception("unhandled error")
        return EXIT_ERROR
