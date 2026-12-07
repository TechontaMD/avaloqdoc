"""Crawl manifest: what was fetched, when, and where the raw HTML lives."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def in_configured_scope(entry: dict[str, Any], roots: Iterable[str]) -> bool:
    """False for a page that was seeded from a Flare root no longer in `flare.roots`.

    Removing a root from the config must remove its pages from the output without touching
    the manifest or the raw files, so putting the root back needs no re-crawl. Pages with no
    recorded root (the site seeds, link-followed pages) are always in scope.
    """
    root = entry.get("root")
    return not root or root_key(root) in {root_key(r) for r in roots}


_DEFAULT_PORTS = {("http", 80), ("https", 443)}


def root_key(url: Any) -> tuple[str, str, str]:
    """A root URL reduced to what identifies it: scheme, host and path, case-folded, without
    a default port, doubled or trailing slashes, query or fragment.

    Pages record the root string they were seeded from. If the config later spells the same
    root differently, an exact comparison would put every page out of scope and `build`
    would empty the output. Anything that is not a string is a key of its own.
    """
    if not isinstance(url, str):
        return "", "", repr(url)
    try:
        parts = urlsplit(url.strip())
    except ValueError:  # not a URL at all, e.g. an unclosed IPv6 bracket
        return "", "", url
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None and (scheme, port) not in _DEFAULT_PORTS:
        host = f"{host}:{port}"
    path = "/".join(part for part in parts.path.split("/") if part).lower()
    return scheme, host, "/" + path


@dataclass
class State:
    pages: dict[str, dict[str, Any]] = field(default_factory=dict)
    roots: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_run: str | None = None

    @classmethod
    def load(cls, path: Path) -> State:
        if not path.exists():
            return cls()
        with path.open(encoding="utf-8") as fh:
            raw = json.load(fh)
        pages = raw.get("pages", {})
        # Until 2026-10-02 `raw_path` was stored with the system's separator, so a manifest
        # written on Windows holds `data\raw\x.html`. A page that is not fetched again keeps
        # what is stored, so it is turned here: the name of a raw file holds no backslash.
        for entry in pages.values():
            stored = entry.get("raw_path") if isinstance(entry, dict) else None
            if isinstance(stored, str) and "\\" in stored:
                entry["raw_path"] = stored.replace("\\", "/")
        return cls(pages=pages, roots=raw.get("roots", {}), last_run=raw.get("last_run"))

    def save(self, path: Path) -> None:
        """Atomic write (tmp file + rename) so a crash mid-run cannot corrupt it."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"last_run": self.last_run, "roots": self.roots, "pages": self.pages}
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, indent=1, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
