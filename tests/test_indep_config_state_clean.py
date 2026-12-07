"""Independent tests for config loading, the crawl manifest and the clean/status CLI paths.

Offline only: nothing here touches Playwright, the network or the real project tree —
every path lives under ``tmp_path``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path

import pytest

from avaloqdoc.clean import INDEX_FILES, clean_targets, remove
from avaloqdoc.cli import EXIT_ERROR, EXIT_OK, main
from avaloqdoc.config import ConfigError, load_config
from avaloqdoc.crawl import is_allowed
from avaloqdoc.state import State, in_configured_scope, root_key

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_CONFIG = REPO_ROOT / "config" / "avaloq.yaml"

MINIMAL = "site:\n  name: x\n  base_url: https://a/\n  seeds: [https://a/]\n"


@pytest.fixture(autouse=True)
def _close_log_handlers():
    """`main()` installs a FileHandler on the root logger; don't leak it into other tests."""
    yield
    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)
        handler.close()


def _yaml(tmp_path: Path, body: str, name: str = "c.yaml") -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _cfg_at(root: Path):
    """The real repo YAML, rooted at an arbitrary (possibly not-yet-created) directory."""
    return load_config(REPO_CONFIG, root=root)


def _mk(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class _Stdin:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


# --------------------------------------------------------------------------- config


def test_missing_config_file_is_config_error(tmp_path):
    with pytest.raises(ConfigError, match="config file not found"):
        load_config(tmp_path / "nope.yaml", root=tmp_path)


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ("paths:\n  raw_dir: r\n", "site.name"),  # `site:` section absent entirely
        ("site:\n", "site.name"),  # present but null -> treated as {}
        ("site:\n  name: x\n  seeds: [https://a/]\n", "site.base_url"),
        ("site:\n  name: x\n  base_url: https://a\n", "site.seeds"),
    ],
    ids=["no-site-section", "null-site-section", "no-base-url", "no-seeds"],
)
def test_missing_required_keys(tmp_path, body, needle):
    with pytest.raises(ConfigError, match=needle):
        load_config(_yaml(tmp_path, body), root=tmp_path)


def test_empty_seeds_list_is_rejected(tmp_path):
    body = "site:\n  name: x\n  base_url: https://a\n  seeds: []\n"
    with pytest.raises(ConfigError, match="seeds must contain at least one URL"):
        load_config(_yaml(tmp_path, body), root=tmp_path)


def test_bad_fetch_mode_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="fetch_mode invalid: curl"):
        load_config(_yaml(tmp_path, MINIMAL + "  fetch_mode: curl\n"), root=tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        MINIMAL + "  allow: ['(']\n",
        MINIMAL + "  deny: ['*bad']\n",
        "site: [\n  name\n",
        "- just\n- a list\n",
        MINIMAL + "  max_pages: plenty\n",
    ],
    ids=["bad-allow-regex", "bad-deny-regex", "yaml-syntax-error", "yaml-not-a-mapping", "bad-int"],
)
def test_bad_values_should_raise_config_error(tmp_path, body):
    with pytest.raises(ConfigError):
        load_config(_yaml(tmp_path, body), root=tmp_path)


def test_index_cap_and_excluded_sections_are_read_and_checked(tmp_path):
    body = (
        MINIMAL
        + "flare:\n  exclude_sections: [PDF Documentation]\noutput:\n  index_max_entries: 0\n"
    )
    cfg = load_config(_yaml(tmp_path, body), root=tmp_path)
    assert cfg.flare.exclude_sections == ["PDF Documentation"]
    assert cfg.output.index_max_entries == 0  # 0 = never split
    with pytest.raises(ConfigError, match="index_max_entries must be >= 0"):
        load_config(_yaml(tmp_path, MINIMAL + "output:\n  index_max_entries: -1\n"), root=tmp_path)


@pytest.mark.parametrize(
    ("body", "names_the_key"),
    [
        (MINIMAL + "flare:\n  exclude_sections: Glossary\n", "flare.exclude_sections"),
        (MINIMAL + "flare:\n  sections: Payments\n", "flare.sections"),
        (MINIMAL + "flare:\n  exclude_sections: [Payments, 7]\n", "flare.exclude_sections"),
        (MINIMAL + "flare:\n  sections: [null]\n", "flare.sections"),
        (MINIMAL + "flare:\n  exclude_sections: {a: b}\n", "flare.exclude_sections"),
        (MINIMAL + "flare:\n  roots: https://a/x.htm\n", "flare.roots` must be a list"),
        (MINIMAL + "output:\n  index_max_entries: 12.7\n", "output.index_max_entries"),
        (MINIMAL + "output:\n  index_max_entries: true\n", "output.index_max_entries"),
        (MINIMAL + 'output:\n  index_max_entries: "5"\n', "output.index_max_entries"),
        (MINIMAL + "output:\n  index_max_entries: null\n", "output.index_max_entries"),
    ],
    ids=[
        "exclude-scalar",
        "sections-scalar",
        "exclude-number",
        "sections-null",
        "exclude-map",
        "roots-scalar",
        "cap-float",
        "cap-bool",
        "cap-string",
        "cap-null",
    ],
)
def test_section_lists_and_the_index_cap_must_be_written_properly(tmp_path, body, names_the_key):
    """A bare string would silently become a list of its letters; 12.7 would become 12."""
    with pytest.raises(ConfigError) as excinfo:
        load_config(_yaml(tmp_path, body), root=tmp_path)
    assert names_the_key in str(excinfo.value)  # the message says which setting is wrong


def test_shipped_config_excludes_pdf_documentation_and_the_duplicate_glossary(cfg):
    assert cfg.flare.exclude_sections == ["PDF Documentation"]
    assert cfg.output.index_max_entries == 800 and cfg.output.write_full is False
    base = "https://docs.avaloq.com"
    for denied in (
        f"{base}/glossary/Glossary.htm",
        f"{base}/Glossary/Glossary.htm",
        f"{base}/GLOSSARY/x.htm",
        f"{base}//glossary/x.htm",
        f"{base}/glossary",
        f"{base}/glossary?x=1",
    ):
        assert not is_allowed(denied, cfg), denied
    for allowed in (
        f"{base}/abs/Glossary/A.htm",
        f"{base}/abs/glossary/a.htm",
        f"{base}/abs/x.htm?next=/glossary/",
        f"{base}/glossary-of-terms/x.htm",
    ):
        assert is_allowed(allowed, cfg), allowed


def test_root_scope_ignores_how_the_root_url_is_spelled():
    entry = {"root": "https://docs.avaloq.com/abs/ABS_webhelp.htm"}
    for same in (
        "https://docs.avaloq.com/abs/ABS_webhelp.htm",
        "https://docs.avaloq.com/abs/ABS_webhelp.htm/",
        "https://DOCS.avaloq.com/abs/abs_webhelp.htm",
        " https://docs.avaloq.com/abs/ABS_webhelp.htm?x=1#top ",
    ):
        assert in_configured_scope(entry, [same]), same
    for other in (
        "https://docs.avaloq.com/glossary/Glossary.htm",
        "http://docs.avaloq.com/abs/ABS_webhelp.htm",
        "https://docs.avaloq.com/abs/ABS_webhelp",
    ):
        assert not in_configured_scope(entry, [other]), other
    assert in_configured_scope({}, []) and in_configured_scope({"root": ""}, [])
    assert not in_configured_scope(entry, [])
    assert root_key("HTTPS://A/b/C/") == ("https", "a", "/b/c")
    assert root_key("https://a:443//b//c") == root_key("https://a/b/c")  # default port, slashes
    assert root_key("https://a:8443/b") != root_key("https://a/b")
    assert root_key("https://a/abs/x.htm") != root_key("https://a/core/R63/x.htm")
    assert root_key(123) != root_key("123") and root_key(None) == root_key(None)
    assert not in_configured_scope({"root": 123}, ["https://a/b"])  # no crash on garbage
    assert root_key("http://[x") == root_key("http://[x")  # not a URL at all: still no crash
    assert not in_configured_scope({"root": "http://[x"}, ["https://a/b"])


def test_the_same_root_may_not_be_listed_twice(tmp_path):
    for second in ("https://a/x.htm", "https://A/x.htm/", "https://a:443//x.htm"):
        body = MINIMAL + f"flare:\n  roots: [https://a/x.htm, {second}]\n"
        with pytest.raises(ConfigError, match="same root twice"):
            load_config(_yaml(tmp_path, body), root=tmp_path)
    ok = MINIMAL + "flare:\n  roots: [https://a/x.htm, https://a/y.htm]\n"
    assert len(load_config(_yaml(tmp_path, ok), root=tmp_path).flare.roots) == 2


def test_defaults_for_optional_keys(tmp_path):
    cfg = load_config(_yaml(tmp_path, MINIMAL), root=tmp_path)
    s = cfg.site
    assert (s.description, s.max_pages, s.max_depth, s.delay_seconds) == ("", 5000, 12, 1.0)
    assert (s.wait_until, s.render_wait_ms, s.page_timeout_ms) == ("networkidle", 300, 45000)
    assert (s.keep_fragment, s.drop_query, s.fetch_mode, s.follow_links) == (
        False,
        False,
        "http",
        True,
    )
    assert s.deny == [] and (cfg.flare.roots, cfg.flare.sections) == ([], [])
    assert cfg.extract.content_selectors == ["main", "article", "body"]
    assert cfg.extract.strip_selectors == ["script", "style", "nav"]
    assert cfg.extract.title_selectors == ["h1", "title"]
    assert cfg.extract.breadcrumb_selector is None and cfg.extract.min_content_chars == 200
    assert cfg.auth.login_url == "https://a/" and cfg.auth.browser_channel is None
    assert cfg.auth.username_selector == "#username" and cfg.auth.otp_selector == "#otp"
    assert cfg.auth.interactive_timeout_s == 600
    assert cfg.auth.profile_dir == (tmp_path / "data/profile").resolve()
    assert cfg.paths.state_file == (tmp_path / "data/state.json").resolve()
    assert cfg.paths.log_dir == (tmp_path / "data/logs").resolve()
    assert cfg.output.pages_dir == "pages" and cfg.output.page_ext == ".md"
    assert cfg.output.write_full is False and cfg.output.link_base == ""  # off since 2026-09-30
    assert cfg.output.index_max_entries == 800 and cfg.flare.exclude_sections == []
    assert cfg.output.skip_crumbs == ["Home"] and cfg.output.section_depth == 1


def test_base_url_is_stripped_but_default_allow_keeps_the_trailing_slash(tmp_path):
    """`site.base_url` loses its trailing `/`; the generated allow regex does not."""
    cfg = load_config(_yaml(tmp_path, MINIMAL), root=tmp_path)
    assert cfg.site.base_url == "https://a"
    assert [p.pattern for p in cfg.site.allow] == ["^https://a/"]
    assert cfg.site.allow[0].match("https://a/x")
    assert not cfg.site.allow[0].match("https://a")


def test_value_normalisation(tmp_path):
    body = MINIMAL + (
        "extract:\n  breadcrumb_selector: ''\n"
        "auth:\n  browser_channel: ''\n"
        "output:\n  pages_dir: '/deep/pages/'\n  section_depth: 0\n  link_base: null\n"
        "  skip_crumbs: []\n"
    )
    cfg = load_config(_yaml(tmp_path, body), root=tmp_path)
    assert cfg.extract.breadcrumb_selector is None
    assert cfg.auth.browser_channel is None
    assert cfg.output.pages_dir == "deep/pages"
    assert cfg.output.section_depth == 1  # clamped by max(1, ...)
    assert cfg.output.link_base == ""
    assert cfg.output.skip_crumbs == ["Home"]  # empty list falls back to the default


def test_paths_resolve_against_root(tmp_path):
    absolute = tmp_path / "elsewhere" / "raw"
    body = MINIMAL + (
        "paths:\n"
        f"  raw_dir: {absolute}\n"
        "  state_file: ../outside/state.json\n"
        "  log_dir: data/./logs\n"
        "output:\n  output_dir: out\n"
    )
    root = tmp_path / "proj"
    root.mkdir()
    cfg = load_config(_yaml(tmp_path, body), root=root)
    assert cfg.root == root.resolve()
    assert cfg.paths.raw_dir == absolute.resolve()
    assert cfg.paths.state_file == (tmp_path / "outside" / "state.json").resolve()
    assert cfg.paths.log_dir == (root / "data" / "logs").resolve()
    assert cfg.output.output_dir == (root / "out").resolve()


def test_root_defaults_to_the_config_grandparent(tmp_path):
    cfg = load_config(_yaml(tmp_path / "config", MINIMAL))
    assert cfg.root == tmp_path.resolve()
    assert cfg.paths.raw_dir == (tmp_path / "data" / "raw").resolve()


def test_repo_config_rooted_in_tmp(cfg, tmp_path):
    """The shipped YAML must keep every writable path inside the given root."""
    assert cfg.root == tmp_path.resolve()
    for path in (
        cfg.paths.raw_dir,
        cfg.paths.state_file,
        cfg.paths.log_dir,
        cfg.output.output_dir,
        cfg.auth.profile_dir,
        cfg.auth.storage_state,
    ):
        assert path.is_relative_to(tmp_path.resolve())
    assert cfg.site.fetch_mode == "http" and cfg.site.delay_seconds >= 0.5
    # One root since 2026-09-30: the standalone /glossary/ root duplicated /abs/Glossary/.
    assert cfg.flare.roots == ["https://docs.avaloq.com/abs/ABS_webhelp.htm"]
    assert cfg.flare.sections == []


# --------------------------------------------------------------------------- state


def test_state_round_trip(tmp_path):
    path = tmp_path / "deep" / "nested" / "state.json"
    state = State(
        pages={"https://a/ü": {"raw_path": "data/raw/ü.html", "etag": None, "n": 3}},
        roots={"https://a/r.htm": {"stamp": "123", "complete": True, "sections": []}},
        last_run="2026-09-22T00:00:00+00:00",
    )
    state.save(path)
    assert path.exists()
    back = State.load(path)
    assert back == state
    assert json.loads(path.read_text(encoding="utf-8")).keys() == {"last_run", "roots", "pages"}
    assert "ü" in path.read_text(encoding="utf-8")  # ensure_ascii=False


def test_state_load_missing_file_is_empty(tmp_path):
    state = State.load(tmp_path / "none.json")
    assert (state.pages, state.roots, state.last_run) == ({}, {}, None)


def test_state_load_tolerates_partial_payload(tmp_path):
    path = _mk(tmp_path / "state.json", '{"pages": {"u": {}}, "extra": 1}')
    state = State.load(path)
    assert state.pages == {"u": {}} and state.roots == {} and state.last_run is None


def test_state_save_leaves_no_temp_file(tmp_path):
    path = tmp_path / "data" / "state.json"
    State(pages={"u": {}}).save(path)
    State(pages={"u": {}, "v": {}}).save(path)
    assert list(path.parent.glob(".state-*.json")) == []


def test_state_save_failure_removes_the_temp_file(tmp_path):
    path = tmp_path / "data" / "state.json"
    State(pages={"u": {}}).save(path)
    bad = State(pages={"u": {"when": object()}})
    with pytest.raises(TypeError):
        bad.save(path)
    assert list(path.parent.glob(".state-*.json")) == []
    assert json.loads(path.read_text(encoding="utf-8"))["pages"] == {"u": {}}  # old file intact


def test_state_save_replaces_a_corrupt_file(tmp_path):
    path = _mk(tmp_path / "state.json", "{not json at all")
    State(last_run="now").save(path)
    assert json.loads(path.read_text(encoding="utf-8"))["last_run"] == "now"


@pytest.mark.parametrize(
    ("body", "exc"),
    [("{oops", json.JSONDecodeError), ("null", AttributeError), ("[1, 2]", AttributeError)],
    ids=["truncated", "null", "list"],
)
def test_state_load_corrupt_file_raises(tmp_path, body, exc):
    """A damaged manifest is not silently reset — callers see the failure."""
    path = _mk(tmp_path / "state.json", body)
    with pytest.raises(exc):
        State.load(path)


# --------------------------------------------------------------------------- clean


def _populate(cfg) -> dict[str, Path]:
    return {
        "raw": _mk(cfg.paths.raw_dir / "a.html"),
        "state": _mk(cfg.paths.state_file, "{}"),
        "tmp_b": _mk(cfg.paths.state_file.parent / ".state-b.json", "{}"),
        "tmp_a": _mk(cfg.paths.state_file.parent / ".state-a.json", "{}"),
        "probe": _mk(cfg.paths.raw_dir.parent / "probe.html"),
        "page": _mk(cfg.output.output_dir / cfg.output.pages_dir / "abs" / "a.md"),
        "index": _mk(cfg.output.output_dir / "llms.txt"),
        "full": _mk(cfg.output.output_dir / "llms-full.txt"),
        "profile": _mk(cfg.auth.profile_dir / "Default" / "Cookies"),
        "session": _mk(cfg.auth.storage_state, "{}"),
        "log": _mk(cfg.paths.log_dir / "avaloqdoc-20260101.log"),
    }


def test_clean_targets_order_is_deterministic(cfg):
    _populate(cfg)
    assert clean_targets(cfg) == [
        cfg.paths.raw_dir,
        cfg.paths.state_file,
        cfg.paths.state_file.parent / ".state-a.json",
        cfg.paths.state_file.parent / ".state-b.json",
        cfg.paths.raw_dir.parent / "probe.html",
        cfg.output.output_dir / cfg.output.pages_dir,
        cfg.output.output_dir / "llms.txt",
        cfg.output.output_dir / "llms-full.txt",
    ]
    assert [p.name for p in clean_targets(cfg, keep_index=True)[-1:]] == [cfg.output.pages_dir]
    assert all(p.name not in INDEX_FILES for p in clean_targets(cfg, keep_index=True))


def test_clean_targets_skips_what_does_not_exist(cfg):
    _mk(cfg.paths.state_file, "{}")
    assert clean_targets(cfg) == [cfg.paths.state_file]


def test_clean_targets_deduplicates_overlapping_config(cfg):
    """raw_dir and output/<pages_dir> pointing at the same tree yields one target."""
    out = dataclasses.replace(
        cfg.output, output_dir=cfg.paths.raw_dir.parent, pages_dir=cfg.paths.raw_dir.name
    )
    merged = dataclasses.replace(cfg, output=out)
    _mk(cfg.paths.raw_dir / "a.html")
    assert clean_targets(merged, keep_index=True) == [cfg.paths.raw_dir]


@pytest.mark.parametrize(
    "field",
    ["root", "profile_dir", "storage_state", "log_dir"],
)
def test_clean_refuses_to_delete_a_protected_path(cfg, field):
    _populate(cfg)
    if field == "root":
        bad = dataclasses.replace(cfg, paths=dataclasses.replace(cfg.paths, raw_dir=cfg.root))
    elif field == "profile_dir":
        out = dataclasses.replace(
            cfg.output, output_dir=cfg.root, pages_dir=str(cfg.auth.profile_dir.parent.name)
        )
        bad = dataclasses.replace(cfg, output=out)
    elif field == "storage_state":
        paths = dataclasses.replace(cfg.paths, state_file=cfg.auth.storage_state)
        bad = dataclasses.replace(cfg, paths=paths)
    else:
        paths = dataclasses.replace(cfg.paths, raw_dir=cfg.paths.log_dir)
        bad = dataclasses.replace(cfg, paths=paths)
    with pytest.raises(ValueError, match="refusing to delete"):
        clean_targets(bad)


def test_remove_handles_files_and_dirs(tmp_path):
    tree = tmp_path / "tree"
    _mk(tree / "sub" / "a.txt")
    lone = _mk(tmp_path / "lone.txt")

    assert remove([tree, lone]) == 2
    assert not tree.exists() and not lone.exists()


def test_remove_handles_symlinks(tmp_path):
    real_dir = tmp_path / "real"
    _mk(real_dir / "keep.txt", "precious")
    dir_link = tmp_path / "dir-link"
    dir_link.symlink_to(real_dir, target_is_directory=True)
    file_link = tmp_path / "file-link"
    file_link.symlink_to(real_dir / "keep.txt")

    assert remove([dir_link, file_link]) == 2
    assert not dir_link.is_symlink() and not file_link.is_symlink()
    assert (real_dir / "keep.txt").read_text(encoding="utf-8") == "precious"


def test_remove_raises_on_a_missing_path(tmp_path):
    with pytest.raises(FileNotFoundError):
        remove([tmp_path / "ghost"])


def test_symlinked_target_deletes_only_the_link(tmp_path):
    outside = tmp_path / "elsewhere"
    _mk(outside / "keep.txt", "precious")
    cfg = _cfg_at(tmp_path / "proj")
    cfg.paths.raw_dir.parent.mkdir(parents=True)
    cfg.paths.raw_dir.symlink_to(outside, target_is_directory=True)
    remove(clean_targets(cfg))
    assert (outside / "keep.txt").exists()


def test_dangling_symlink_is_a_clean_target(tmp_path):
    cfg = _cfg_at(tmp_path / "proj")
    cfg.output.output_dir.mkdir(parents=True)
    link = cfg.output.output_dir / "llms.txt"
    link.symlink_to(cfg.output.output_dir / "gone.txt")
    assert clean_targets(cfg) != []


def test_keep_index_survives_an_empty_pages_dir(tmp_path):
    cfg = _cfg_at(tmp_path / "proj")
    cfg = dataclasses.replace(cfg, output=dataclasses.replace(cfg.output, pages_dir=""))
    index = _mk(cfg.output.output_dir / "llms.txt")
    remove(clean_targets(cfg, keep_index=True))
    assert index.exists()


# --------------------------------------------------------------------------- cli


def _patch_cfg(monkeypatch, cfg, *, tty: bool = False) -> None:
    monkeypatch.setattr("avaloqdoc.cli.load_config", lambda path: cfg)
    monkeypatch.setattr("sys.stdin", _Stdin(tty))


def test_clean_dry_run_with_keep_index(cfg, monkeypatch, capsys):
    files = _populate(cfg)
    _patch_cfg(monkeypatch, cfg)
    assert main(["clean", "--keep-index", "--dry-run"]) == EXIT_OK
    header, _, listed = capsys.readouterr().out.partition("\n")
    assert header == "would remove (keeping llms.txt / llms-full.txt / search index):"
    assert "llms" not in listed  # the index files are not listed at all
    assert "data/raw/\n" in listed  # directories are listed with a trailing slash
    assert "output/pages/\n" in listed
    assert "data/state.json\n" in listed
    assert all(p.exists() for p in files.values())


def test_clean_reports_nothing_to_clean(tmp_path, monkeypatch, capsys):
    cfg = _cfg_at(tmp_path)
    _patch_cfg(monkeypatch, cfg)
    assert main(["clean"]) == EXIT_OK
    assert capsys.readouterr().out == "nothing to clean\n"


def test_clean_refuses_without_yes_when_not_a_tty(cfg, monkeypatch, capsys):
    files = _populate(cfg)
    _patch_cfg(monkeypatch, cfg, tty=False)
    assert main(["clean"]) == EXIT_ERROR
    captured = capsys.readouterr()
    assert "refusing to delete without --yes" in captured.err
    assert "will remove (including llms.txt / llms-full.txt / search index):" in captured.out
    assert all(p.exists() for p in files.values())


def test_clean_with_yes_removes_everything_but_the_login(cfg, monkeypatch, capsys):
    files = _populate(cfg)
    _patch_cfg(monkeypatch, cfg, tty=False)
    assert main(["clean", "--yes"]) == EXIT_OK
    assert "removed 8 item(s)" in capsys.readouterr().out
    for key in ("raw", "state", "tmp_a", "tmp_b", "probe", "page", "index", "full"):
        assert not files[key].exists(), key
    for key in ("profile", "session", "log"):
        assert files[key].exists(), key


@pytest.mark.parametrize("answer", ["y", " YES \n"])
def test_clean_interactive_confirmation(cfg, monkeypatch, capsys, answer):
    files = _populate(cfg)
    _patch_cfg(monkeypatch, cfg, tty=True)
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt="": prompts.append(prompt) or answer)
    assert main(["clean"]) == EXIT_OK
    assert prompts == ["proceed? [y/N] "]
    assert "removed 8 item(s); next `run` will re-fetch everything" in capsys.readouterr().out
    assert not files["raw"].exists() and files["session"].exists()


@pytest.mark.parametrize("answer", ["n", "", "yeah"])
def test_clean_interactive_abort(cfg, monkeypatch, capsys, answer):
    files = _populate(cfg)
    _patch_cfg(monkeypatch, cfg, tty=True)
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    assert main(["clean"]) == EXIT_ERROR
    assert "aborted" in capsys.readouterr().out
    assert all(p.exists() for p in files.values())


def test_clean_protected_path_returns_error(cfg, monkeypatch, capsys):
    _populate(cfg)
    bad = dataclasses.replace(cfg, paths=dataclasses.replace(cfg.paths, raw_dir=cfg.root))
    _patch_cfg(monkeypatch, bad, tty=True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert main(["clean", "--yes"]) == EXIT_ERROR
    assert "refusing to delete" in capsys.readouterr().err
    assert (cfg.auth.profile_dir / "Default" / "Cookies").exists()


def test_status_reports_manifest_and_login(cfg, monkeypatch, capsys):
    State(
        pages={"https://a/1": {"raw_path": "data/raw/1.html"}, "https://a/2": {}},
        roots={"https://a/r.htm": {"entries": 3, "selected": 2, "stamp": "9", "complete": True}},
        last_run="2026-09-22T01:02:03+00:00",
    ).save(cfg.paths.state_file)
    _patch_cfg(monkeypatch, cfg)
    assert main(["status"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "last_run:  2026-09-22T01:02:03+00:00" in out
    assert "pages:     2 tracked, 1 with HTML" in out
    assert "entries=3 selected=2 sections=all stamp=9 complete=True" in out
    assert f"profile:   {cfg.auth.profile_dir} (missing — run login)" in out
    assert f"session:   {cfg.auth.storage_state} (missing — run login)" in out
    assert str(cfg.output.output_dir / "llms.txt") in out


def test_status_on_a_corrupt_manifest_exits_with_error(cfg, monkeypatch, capsys):
    _mk(cfg.paths.state_file, "{broken")
    _patch_cfg(monkeypatch, cfg)
    assert main(["status"]) == EXIT_ERROR
    assert "unhandled error" in capsys.readouterr().err


def test_main_reports_a_bad_config_path(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "missing.yaml"), "status"]) == EXIT_ERROR
    assert "config: config file not found" in capsys.readouterr().err


def test_main_requires_a_subcommand():
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2


def test_main_maps_keyboard_interrupt_to_130(cfg, monkeypatch, capsys):
    def boom(_cfg, _args):
        raise KeyboardInterrupt

    _patch_cfg(monkeypatch, cfg)
    monkeypatch.setattr("avaloqdoc.cli.cmd_status", boom)
    assert main(["status"]) == 130
    assert "interrupted" in capsys.readouterr().err


@pytest.mark.parametrize("bad", [RuntimeError("kaboom"), None], ids=["raises", "returns-None"])
def test_main_swallows_command_failures(cfg, monkeypatch, capsys, bad):
    def fn(_cfg, _args):
        if bad is not None:
            raise bad
        return None

    _patch_cfg(monkeypatch, cfg)
    monkeypatch.setattr("avaloqdoc.cli.cmd_status", fn)
    assert main(["-v", "status"]) == EXIT_ERROR
    assert "unhandled error" in capsys.readouterr().err


def test_refuses_a_target_outside_the_project_root(tmp_path):
    """An absolute raw_dir elsewhere on disk must never be rm-tree'd by `clean`."""
    outside = tmp_path / "shared-mount"
    _mk(outside / "keep.txt")
    cfg = _cfg_at(tmp_path / "proj")
    cfg = dataclasses.replace(cfg, paths=dataclasses.replace(cfg.paths, raw_dir=outside))
    with pytest.raises(ValueError, match="outside the project root"):
        clean_targets(cfg)
    assert (outside / "keep.txt").exists()


def test_refuses_a_pages_dir_that_escapes_output(tmp_path):
    cfg = _cfg_at(tmp_path / "proj")
    _mk(tmp_path / "elsewhere" / "x.md")
    cfg.output.output_dir.mkdir(parents=True)
    bad = dataclasses.replace(cfg.output, pages_dir="../../elsewhere")
    with pytest.raises(ValueError, match="outside the project root"):
        clean_targets(dataclasses.replace(cfg, output=bad))


def test_crawl_rejects_a_malformed_section_before_opening_a_browser(cfg, monkeypatch, capsys):
    _patch_cfg(monkeypatch, cfg)

    def boom(*_a, **_k):
        raise AssertionError("browser must not be opened")

    monkeypatch.setattr("avaloqdoc.auth.browser_context", boom)
    assert main(["crawl", "--section", "Technology > APIs > "]) == EXIT_ERROR
    assert "invalid section filter" in capsys.readouterr().err


def test_a_manifest_written_on_windows_by_older_code_is_read_with_forward_slashes(tmp_path):
    """Until 2026-10-02 `raw_path` was stored with the system's separator. A page that is not
    fetched again keeps its stored path, so the backslashes are turned at load: on macOS
    `data\\raw\\x.html` would be one odd file name, not a path."""
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps(
            {
                "pages": {
                    "https://d/a.htm": {"raw_path": "data\\raw\\aa.html", "title": "A"},
                    "https://d/b.htm": {"raw_path": "data/raw/bb.html"},
                    "https://d/c.htm": {"title": "no raw file yet"},
                }
            }
        ),
        encoding="utf-8",
    )
    pages = State.load(path).pages
    assert pages["https://d/a.htm"] == {"raw_path": "data/raw/aa.html", "title": "A"}
    assert pages["https://d/b.htm"] == {"raw_path": "data/raw/bb.html"}
    assert pages["https://d/c.htm"] == {"title": "no raw file yet"}
