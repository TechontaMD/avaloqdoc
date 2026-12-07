import dataclasses
from pathlib import Path

import pytest

from avaloqdoc.clean import clean_targets, remove
from avaloqdoc.cli import EXIT_ERROR, EXIT_OK, main

ROOT = Path(__file__).resolve().parent.parent
CONFIG = str(ROOT / "config" / "avaloq.yaml")


# The first lines of a section index as `build` writes it.
GENERATED = "# N: Technology\n\nGenerated 2026-09-30. Index of the 3 pages under Technology.\n"


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _populate(cfg):
    """A project root that looks like it has been crawled, built, probed and logged in."""
    raw = _touch(cfg.paths.raw_dir / "abc.html")
    state = _touch(cfg.paths.state_file, "{}")
    tmp_state = _touch(cfg.paths.state_file.parent / ".state-xyz.json", "{}")
    probe = _touch(cfg.paths.raw_dir.parent / "probe.html")
    page = _touch(cfg.output.output_dir / cfg.output.pages_dir / "abs" / "a.md")
    index = _touch(cfg.output.output_dir / "llms.txt")
    full = _touch(cfg.output.output_dir / "llms-full.txt")
    profile = _touch(cfg.auth.profile_dir / "Default" / "Cookies")
    session = _touch(cfg.auth.storage_state, "{}")
    log = _touch(cfg.paths.log_dir / "avaloqdoc-20260101.log")
    env = _touch(cfg.root / ".env")
    return {
        "raw": raw,
        "state": state,
        "tmp_state": tmp_state,
        "probe": probe,
        "page": page,
        "index": index,
        "full": full,
        "profile": profile,
        "session": session,
        "log": log,
        "env": env,
    }


def test_default_removes_everything_but_login_and_logs(cfg):
    f = _populate(cfg)
    targets = clean_targets(cfg)
    assert cfg.paths.raw_dir.resolve() in targets
    assert f["index"].resolve() in targets
    assert f["full"].resolve() in targets
    assert f["tmp_state"].resolve() in targets

    remove(targets)

    for key in ("raw", "state", "tmp_state", "probe", "page", "index", "full"):
        assert not f[key].exists(), key
    assert not (cfg.output.output_dir / cfg.output.pages_dir).exists()
    for key in ("profile", "session", "log", "env"):
        assert f[key].exists(), key


def test_keep_index_leaves_llms_files(cfg):
    f = _populate(cfg)
    remove(clean_targets(cfg, keep_index=True))
    assert f["index"].exists()
    assert f["full"].exists()
    assert not f["page"].exists()
    assert not f["raw"].exists()
    assert not f["state"].exists()
    assert f["session"].exists()


def test_nothing_to_clean_on_fresh_root(cfg):
    assert clean_targets(cfg) == []


def test_refuses_when_target_contains_login(cfg):
    """A misconfigured raw_dir that is an ancestor of the profile must not be wiped."""
    _populate(cfg)
    paths = dataclasses.replace(cfg.paths, raw_dir=cfg.auth.profile_dir.parent)
    bad = dataclasses.replace(cfg, paths=paths)
    with pytest.raises(ValueError, match="refusing"):
        clean_targets(bad)


def test_cli_dry_run_deletes_nothing(tmp_path, capsys, monkeypatch):
    from avaloqdoc.config import load_config

    cfg = load_config(CONFIG, root=tmp_path)
    f = _populate(cfg)
    monkeypatch.setattr("avaloqdoc.cli.load_config", lambda path: cfg)
    assert main(["clean", "--dry-run"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "would remove" in out
    assert "llms.txt" in out
    assert all(p.exists() for p in f.values())


def test_cli_non_interactive_needs_yes(tmp_path, capsys, monkeypatch):
    from avaloqdoc.config import load_config

    cfg = load_config(CONFIG, root=tmp_path)
    f = _populate(cfg)
    monkeypatch.setattr("avaloqdoc.cli.load_config", lambda path: cfg)
    monkeypatch.setattr("sys.stdin", type("NoTTY", (), {"isatty": staticmethod(lambda: False)})())
    assert main(["clean"]) == EXIT_ERROR
    assert f["raw"].exists()

    assert main(["clean", "--yes", "--keep-index"]) == EXIT_OK
    assert not f["raw"].exists()
    assert f["index"].exists()
    assert f["session"].exists()


def test_section_indexes_are_removed_file_by_file(cfg):
    """Issue #10: a split index lives in output/<section>/llms.txt files."""
    f = _populate(cfg)
    out = cfg.output.output_dir
    deep = _touch(out / "technology" / "fundamentals" / "llms.txt", GENERATED)
    mid = _touch(out / "technology" / "llms.txt", GENERATED)
    other = _touch(out / "payments" / "llms.txt", GENERATED)
    mine = _touch(out / "payments" / "notes.txt")  # not ours: must survive
    in_pages = _touch(out / cfg.output.pages_dir / "abs" / "llms.txt")

    kept = clean_targets(cfg, keep_index=True)
    assert not {deep.resolve(), mid.resolve(), other.resolve()} & set(kept)

    targets = clean_targets(cfg)
    assert {deep.resolve(), mid.resolve(), other.resolve(), f["index"].resolve()} <= set(targets)
    assert in_pages.resolve() not in targets  # goes with the pages directory, not as an index
    assert (out / "technology").resolve() not in targets  # never a directory under output/

    remove(targets, prune_under=out)
    assert not (out / "technology").exists()  # emptied directories are pruned
    assert mine.read_text(encoding="utf-8") == "x" and not other.exists()
    assert out.exists()


def test_clean_leaves_things_named_like_an_index_that_build_did_not_write(cfg):
    _populate(cfg)
    out = cfg.output.output_dir
    section = _touch(out / "payments" / "llms.txt", GENERATED)
    mine = _touch(out / "notes" / "llms.txt", "my own notes")  # same name, not generated
    folder = out / "archive" / "llms.txt"  # a directory of that name
    _touch(folder / "important.dat")
    targets = clean_targets(cfg)
    assert section.resolve() in targets
    assert mine.resolve() not in targets and folder.resolve() not in targets
    remove(targets, prune_under=out)
    assert (
        mine.read_text(encoding="utf-8") == "my own notes" and (folder / "important.dat").exists()
    )
    assert not section.exists() and not (out / "payments").exists()


def test_cli_clean_prunes_the_directories_of_the_section_indexes(tmp_path, capsys, monkeypatch):
    from avaloqdoc.config import load_config

    cfg = load_config(CONFIG, root=tmp_path)
    monkeypatch.setattr("avaloqdoc.cli.load_config", lambda *a, **k: cfg)
    _populate(cfg)
    out = cfg.output.output_dir
    _touch(out / "technology" / "fundamentals" / "llms.txt", GENERATED)
    _touch(out / "technology" / "llms.txt", GENERATED)
    assert main(["clean", "--yes"]) == EXIT_OK
    assert not (out / "technology").exists()  # emptied directories go, through the CLI too
    assert out.is_dir()  # the output directory itself is never removed
    assert not (out / "llms.txt").exists()


def test_clean_leaves_a_directory_named_like_the_top_level_files(cfg):
    _populate(cfg)
    out = cfg.output.output_dir
    (out / "llms.txt").unlink()
    (out / "llms-full.txt").unlink()
    _touch(out / "llms.txt" / "mine.txt")  # directories, not files `build` wrote
    _touch(out / "llms-full.txt" / "mine.txt")
    targets = clean_targets(cfg)
    assert (out / "llms.txt").resolve() not in targets
    assert (out / "llms-full.txt").resolve() not in targets
    remove(targets, prune_under=out)
    assert (out / "llms.txt" / "mine.txt").exists() and (
        out / "llms-full.txt" / "mine.txt"
    ).exists()
