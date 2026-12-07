"""`clean`: remove crawl cache, manifest and generated output so the next `run` starts over.

Never touches the login (`auth.profile_dir`, `auth.storage_state`), `.env`, or `data/logs/`,
and refuses any target that does not live inside the project root.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from avaloqdoc.config import Config
from avaloqdoc.llms import index_files, prune_empty_dirs
from avaloqdoc.search import (
    EMPTY,
    FOREIGN,
    NOT_A_FILE,
    OWN_STATES,
    UNREADABLE,
    index_path,
    index_sidecars,
    index_state,
)

log = logging.getLogger(__name__)

INDEX_FILES = ("llms.txt", "llms-full.txt")


def clean_targets(cfg: Config, *, keep_index: bool = False) -> list[Path]:
    """Existing paths `clean` would delete, in deletion order.

    Always: raw HTML cache, state manifest (+ leftover atomic-write temp files), `probe.html`,
    and `output/<pages_dir>/`. Unless `keep_index`: `llms.txt`, the section indexes
    (`output/<section>/.../llms.txt`), `llms-full.txt` and the search index as well. Section
    indexes are removed file by file, never as directories, so anything else stored under
    output/ survives. The search index is removed only if it is one this tool wrote.
    """
    candidates: list[Path] = [
        cfg.paths.raw_dir,
        cfg.paths.state_file,
        *sorted(cfg.paths.state_file.parent.glob(".state-*.json")),
        cfg.paths.raw_dir.parent / "probe.html",
    ]
    pages = cfg.output.output_dir / cfg.output.pages_dir
    if pages.absolute() != cfg.output.output_dir.absolute():
        candidates.append(pages)
    else:  # empty pages_dir: the pages live next to the index; never wipe output/ wholesale
        log.warning("output.pages_dir is empty; only llms files are cleaned under output/")
    if not keep_index:
        # A directory of one of these names is not something `build` wrote: leave it alone.
        candidates += [
            path
            for path in (cfg.output.output_dir / name for name in INDEX_FILES)
            if path.is_symlink() or not path.is_dir()
        ]
        candidates += index_files(cfg.output)
        search_index = index_path(cfg.output, cfg.search)
        state = index_state(search_index)[0]
        if state in (*OWN_STATES, EMPTY):  # an empty file: what a build leaves that died at once
            candidates.append(search_index)
            # SQLite's journal of an interrupted index build; useless without the index.
            candidates += [
                path
                for path in index_sidecars(search_index)
                if path.is_file() and not path.is_symlink()
            ]

    protected = [
        p.resolve()
        for p in (cfg.root, cfg.auth.profile_dir, cfg.auth.storage_state, cfg.paths.log_dir)
    ]
    protected.append(cfg.output.output_dir.resolve())
    targets: list[Path] = []
    for path in candidates:
        path = Path(os.path.normpath(path.absolute()))  # lexical, keeps symlinks unresolved
        if not (path.is_symlink() or path.exists()):
            continue
        # A symlink is only ever unlinked, so what it points to is irrelevant. A real
        # directory is removed recursively, so nothing protected may live inside it.
        real = path.resolve()
        root = protected[0]
        inside = path.is_relative_to(root) and (path.is_symlink() or real.is_relative_to(root))
        if not inside:
            raise ValueError(f"refusing to delete {path}: outside the project root {root}")
        for keep in protected:
            if path == keep or real == keep:
                raise ValueError(f"refusing to delete {path}: protected path")
            if not path.is_symlink() and keep.is_relative_to(real):
                raise ValueError(f"refusing to delete {path}: it contains {keep}")
        if path not in targets:
            targets.append(path)
    return targets


def left_in_place(cfg: Config, *, keep_index: bool = False) -> list[tuple[Path, str]]:
    """What `clean` leaves alone at the index's name and at the journal names, and why.

    Said in the listing, because its header names the search index as one of the things
    removed, and an operator who sees no index in the list would otherwise not know why; a
    link or a directory at a journal name makes the next `build` refuse, so it is named too.
    """
    if keep_index:
        return []
    search_index = index_path(cfg.output, cfg.search)
    state = index_state(search_index)[0]
    reasons = {
        FOREIGN: "not a search index this tool wrote",
        NOT_A_FILE: "a symbolic link or not a file",
        UNREADABLE: "not readable for this user",
    }
    left = [(search_index, reasons[state])] if state in reasons else []
    if state in (*OWN_STATES, EMPTY):
        for sidecar in index_sidecars(search_index):
            if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
                left.append((sidecar, "a symbolic link or not a file"))
    return left


def remove(paths: list[Path], prune_under: Path | None = None) -> int:
    """Delete each path (file or tree). Returns the number removed.

    With `prune_under`, a directory below it that a removed file leaves empty is removed too
    (the directories of the section indexes).
    """
    removed = 0
    for path in paths:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
            if prune_under is not None and prune_under.resolve() in path.parent.resolve().parents:
                prune_empty_dirs(path.parent, prune_under)
        log.info("removed %s", path)
        removed += 1
    return removed
