"""Every state the index file can be in, against every command that touches it.

Four review rounds each found one more state in which some command gave a traceback, a wrong
diagnosis, or advice that did not repair anything. This file is the table that must hold
instead of the single cases: for each state, what `search`, `status`, `index`, `index
--rebuild` and `clean` do, and that none of them ends in a traceback. Where `index` is the
advice it is run, and `search` must work afterwards. Where `index` refuses, what its message
asks for is done (`Expect.remedy`: the file moved away, the permission given, the other
writer gone), and `index` must work then.

A state is made by a function that is given a config whose output has the pages of `DOCS`.
"""

import contextlib
import os
import re
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from test_search import DOCS, doc, needs_permissions

from avaloqdoc import cli, search
from avaloqdoc.clean import clean_targets, left_in_place
from avaloqdoc.llms import write_outputs
from avaloqdoc.search import (
    OWN,
    SearchIndex,
    build_index,
    index_path,
    index_sidecars,
    index_state,
    is_search_index,
)

# Since SQLite 3.44 `PRAGMA quick_check` also asks FTS5 whether the full-text data fits the
# stored text. An older SQLite does not: there `status` cannot see such damage (`index` can).
QUICK_CHECK_ASKS_FTS5 = sqlite3.sqlite_version_info >= (3, 44, 0)


def journal_of(target):
    return target.with_name(target.name + "-journal")


def interrupt(target, statements):
    """Leave `target` as a process killed in the middle of a write transaction leaves it:
    part of the new pages in the file, the journal with the old ones next to it."""
    journal = journal_of(target)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("PRAGMA synchronous = OFF")  # the journal header is complete from the start
    conn.execute("PRAGMA cache_size = 5")  # so that pages are written to the file at once
    conn.execute("BEGIN IMMEDIATE")
    for statement in statements:
        statement(conn) if callable(statement) else conn.execute(statement)
    halfway = target.read_bytes(), journal.read_bytes()
    conn.execute("ROLLBACK")
    before = target.read_bytes()
    conn.close()
    target.write_bytes(halfway[0])
    journal.write_bytes(halfway[1])
    assert halfway[0] != before, "the transaction must have reached the file"
    # Make sure this is that state: on a copy, SQLite restores the old content when it opens it.
    copy = target.parent / "copy-of-state"
    copy.mkdir()
    shutil.copy(target, copy / target.name)
    shutil.copy(journal, copy / journal.name)
    with contextlib.closing(sqlite3.connect(copy / target.name)) as check:
        check.execute("SELECT count(*) FROM sqlite_master").fetchall()
    assert (copy / target.name).read_bytes() == before
    shutil.rmtree(copy)


BIG = "INSERT INTO pages_fts(rowid, title, path, body) VALUES (?, 'junk', 'junk', ?)"


def junk(conn):
    for row in range(900_000, 900_040):
        conn.execute(BIG, (row, f"junk{row} " * 20_000))


# --------------------------------------------------------------------------- the states


def missing(cfg, target):
    pass


def empty_file(cfg, target):
    target.write_bytes(b"")


def empty_file_and_stale_journal(cfg, target):
    target.write_bytes(b"")
    journal_of(target).write_bytes(b"\x00" * 512)


def other_schema_version(cfg, target):
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("PRAGMA user_version = 99")
    conn.close()


def foreign_text(cfg, target):
    target.write_text("my notes", encoding="utf-8")


def foreign_database(cfg, target):
    conn = sqlite3.connect(target)
    conn.execute("CREATE TABLE mine (x)")
    conn.commit()
    conn.close()


def own_index_with_a_damaged_header(cfg, target):
    """The first bytes are gone, and with them what tells the file from someone else's."""
    build_index(cfg.output, cfg.search)
    _overwrite(target, 0, 16)


def symbolic_link(cfg, target):
    outside = cfg.root / "outside.sqlite"
    build_index(cfg.output, cfg.search)
    target.rename(outside)
    target.symlink_to(outside)


def directory(cfg, target):
    target.mkdir()


def complete(cfg, target):
    build_index(cfg.output, cfg.search)


def marked_only(cfg, target):
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {search.APPLICATION_ID}")
    conn.close()


def killed_while_marking(cfg, target):
    journal = journal_of(target)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("PRAGMA synchronous = OFF")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(f"PRAGMA application_id = {search.APPLICATION_ID}")
    saved = journal.read_bytes()
    conn.execute("COMMIT")
    conn.close()
    journal.write_bytes(saved)


def killed_first_build(cfg, target):
    marked_only(cfg, target)
    interrupt(target, [lambda conn: search._create_schema(conn, cfg.search.tokenizer), junk])


def killed_update(cfg, target):
    build_index(cfg.output, cfg.search)
    interrupt(target, ["DELETE FROM pages", "DELETE FROM pages_fts", junk])


def _overwrite(target, start, stop=None):
    data = bytearray(target.read_bytes())
    stop = len(data) if stop is None else stop
    data[start:stop] = b"\xff" * (stop - start)
    target.write_bytes(bytes(data))


def damaged_after_the_header(cfg, target):
    build_index(cfg.output, cfg.search)
    _overwrite(target, 100)


def damaged_so_that_sqlite_cannot_open_it(cfg, target):
    """All that is left is what marks the file as this tool's: SQLite's magic and the id."""
    build_index(cfg.output, cfg.search)
    _overwrite(target, 16, 68)
    _overwrite(target, 72)
    assert is_search_index(target)
    # closed by hand: an open connection keeps Windows from deleting the file afterwards
    with contextlib.closing(sqlite3.connect(target)) as conn:
        with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
            conn.execute("BEGIN IMMEDIATE")


def damaged_where_no_search_reads(cfg, target):
    """One page of the file is garbage: the one that holds the index over the file names,
    which a search never reads. Only a check of the whole file finds it."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target)
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    (page,) = conn.execute(
        "SELECT rootpage FROM sqlite_master WHERE name = 'sqlite_autoindex_pages_1'"
    ).fetchone()
    conn.close()
    _overwrite(target, (page - 1) * size, page * size)
    with SearchIndex(cfg.output, cfg.search) as index:  # make sure this is that state
        assert index.search("forever").hits
        with pytest.raises(search.SearchError, match="is damaged"):
            index.check()


def damaged_full_text_data(cfg, target):
    """The file is sound as a database, but the full-text data no longer fits the text:
    FTS5's record of one page's length is gone."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("DELETE FROM pages_fts_docsize WHERE id = (SELECT max(id) FROM pages_fts_docsize)")
    conn.close()


def damaged_schema_text(cfg, target):
    """A byte of the stored CREATE TABLE text is not UTF-8. SQLite quotes that text in its
    error message, which Python's sqlite3 then cannot decode: a `UnicodeDecodeError`, not an
    `sqlite3.Error`."""
    build_index(cfg.output, cfg.search)
    data = bytearray(target.read_bytes())
    at = data.find(b"tokenize", 0, 4096)
    assert at > 0, "the schema text is on the first page"
    data[at + 2] = 0xF9
    target.write_bytes(bytes(data))
    with contextlib.closing(sqlite3.connect(target)) as conn:
        with pytest.raises(UnicodeDecodeError):
            conn.execute("SELECT 1 FROM pages_fts WHERE pages_fts MATCH 'a'")


def damaged_and_the_journal_of_a_killed_update(cfg, target):
    """SQLite undoes the killed update from the journal, but the damage is elsewhere."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target)
    (page,) = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'meta'").fetchone()
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()

    def many_pages(conn):
        for row in range(900_000, 900_040):
            conn.execute(
                "INSERT INTO pages(file, url, digest) VALUES (?, ?, 'd')", (str(row), "u" * 20_000)
            )

    interrupt(target, ["DELETE FROM pages", many_pages])
    _overwrite(target, (page - 1) * size, page * size)


def a_table_dropped_by_another_program(cfg, target):
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("DROP TABLE meta")
    conn.close()


def a_row_deleted_by_another_program(cfg, target):
    """The two tables no longer name the same pages; the next update would hit a duplicate."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("DELETE FROM pages_fts WHERE rowid = (SELECT max(id) FROM pages)")
    conn.close()


def unreadable_file(cfg, target):
    build_index(cfg.output, cfg.search)
    target.chmod(0o000)


def write_only_file(cfg, target):
    """May be written but not read: the one permission case the write check does not see."""
    build_index(cfg.output, cfg.search)
    target.chmod(0o200)


def read_only_empty_file(cfg, target):
    """What a killed first build leaves, made read-only: `build` must see it before writing."""
    target.write_bytes(b"")
    target.chmod(0o444)


def read_only_file(cfg, target):
    build_index(cfg.output, cfg.search)
    target.chmod(0o444)


def read_only_directory(cfg, target):
    build_index(cfg.output, cfg.search)
    target.parent.chmod(0o555)


def read_only_directory_and_killed_update(cfg, target):
    killed_update(cfg, target)
    target.parent.chmod(0o555)


def read_only_file_and_killed_update(cfg, target):
    killed_update(cfg, target)
    target.chmod(0o444)


def journal_is_a_directory(cfg, target):
    build_index(cfg.output, cfg.search)
    journal_of(target).mkdir()


def journal_is_a_link_to_a_file(cfg, target):
    build_index(cfg.output, cfg.search)
    other = cfg.root / "other-file.bin"
    other.write_bytes(b"\x00" + b"THEIRS " * 100)
    journal_of(target).symlink_to(other)


def journal_is_a_dangling_link(cfg, target):
    build_index(cfg.output, cfg.search)
    journal_of(target).symlink_to(cfg.root / "nowhere")


def journal_is_a_hard_link(cfg, target):
    """A regular file by every test but one: SQLite would write the journal into, and
    delete, a file that has another name somewhere on the same file system."""
    build_index(cfg.output, cfg.search)
    other = cfg.root / "other-file.bin"
    other.write_bytes(b"\x00" + b"IMPORTANT " * 100)
    os.link(other, journal_of(target))


def unreadable_journal_of_a_killed_update(cfg, target):
    killed_update(cfg, target)
    journal_of(target).chmod(0o000)


def read_only_journal_of_a_killed_update(cfg, target):
    """SQLite undoes a killed update only with a journal it may also write."""
    killed_update(cfg, target)
    journal_of(target).chmod(0o444)


def wal_mode(cfg, target):
    """Another SQLite program switched the index to a write-ahead log and closed it."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.close()
    assert not any(sidecar.exists() for sidecar in index_sidecars(target))


def wal_mode_with_its_files(cfg, target):
    """That program was killed while it had the index open: `-wal` holds what it wrote."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("INSERT INTO meta(key, value) VALUES ('theirs', 'x')")
    files = [target, *index_sidecars(target)]
    saved = {path: path.read_bytes() for path in files if path.exists()}
    conn.close()
    for path, data in saved.items():
        path.write_bytes(data)
    assert target.with_name(target.name + "-wal").stat().st_size > 0


def wal_file_next_to_a_rollback_mode_index(cfg, target):
    """A program in WAL mode was killed after deleting rows, and the header was put back to
    rollback mode (an edited header, or a backup restored next to an old `-wal`). SQLite
    reads the `-wal` whatever the header says."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("DELETE FROM pages WHERE id % 3 = 0")
    files = [target, *index_sidecars(target)]
    saved = {path: path.read_bytes() for path in files if path.exists()}
    conn.close()
    for path, data in saved.items():
        path.write_bytes(data)
    head = bytearray(target.read_bytes())
    head[18] = head[19] = 1
    target.write_bytes(bytes(head))
    target.with_name(target.name + "-shm").unlink()
    assert target.with_name(target.name + "-wal").stat().st_size > 0


def empty_wal_file_next_to_the_index(cfg, target):
    """What a WAL program that truncates its log leaves when killed: nothing in it."""
    build_index(cfg.output, cfg.search)
    target.with_name(target.name + "-wal").write_bytes(b"")


def wal_mode_in_a_read_only_directory(cfg, target):
    wal_mode(cfg, target)
    target.parent.chmod(0o555)


def tokenizer_this_sqlite_lacks(cfg, target):
    """An index built where SQLite has a tokenizer that the SQLite here does not know."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute(
        "UPDATE sqlite_master SET sql = replace(sql, ?, 'newtok') WHERE name = 'pages_fts'",
        (cfg.search.tokenizer,),
    )
    conn.execute("UPDATE meta SET value = 'newtok' WHERE key = 'tokenizer'")
    conn.close()


def junk_without_full_text(conn):
    """Enough rows to reach the file, in a table that needs no tokenizer."""
    for row in range(40):
        conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (f"junk{row}", "junk " * 20_000))


def tokenizer_this_sqlite_lacks_and_killed_update(cfg, target):
    """Such an index, and a write to it was killed: the journal lies next to it."""
    tokenizer_this_sqlite_lacks(cfg, target)
    interrupt(target, ["DELETE FROM pages", junk_without_full_text])


def tokenizer_this_sqlite_lacks_in_wal_mode(cfg, target):
    """Such an index, switched to WAL mode: asking for its tokenizer must not open it."""
    tokenizer_this_sqlite_lacks(cfg, target)
    conn = sqlite3.connect(target)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.close()
    assert not any(sidecar.exists() for sidecar in index_sidecars(target))


HELD: list[sqlite3.Connection] = []  # connections a state keeps open; closed after the test


def held_by_a_writer(cfg, target):
    """Another process is in the middle of an update that has reached the file."""
    build_index(cfg.output, cfg.search)
    conn = sqlite3.connect(target, isolation_level=None)
    HELD.append(conn)
    conn.execute("PRAGMA cache_size = 5")
    conn.execute("BEGIN IMMEDIATE")
    junk(conn)
    assert journal_of(target).stat().st_size > 0


# ------------------------------------------------- what the messages ask for, done


def move_away(cfg, target):
    target.rename(target.with_name("moved-away"))


def remove_it(cfg, target):
    target.rmdir() if target.is_dir() and not target.is_symlink() else target.unlink()


def remove_the_journal(cfg, target):
    remove_it(cfg, journal_of(target))


def give_permissions(cfg, target):
    target.parent.chmod(0o755)
    for path in (target, journal_of(target)):
        if path.is_file():
            path.chmod(0o644)


def let_the_writer_go(cfg, target):
    while HELD:
        conn = HELD.pop()
        conn.execute("ROLLBACK")
        conn.close()


@dataclass
class Expect:
    """What must happen in a state. A text is a part of the message; "" means it works."""

    search: str  # "" = results; otherwise exit 1 with this text on stderr
    status: str  # a part of the `search:` line of `status`
    index: str  # "" = `index` succeeds and `search` works afterwards; otherwise its message
    clean: bool  # `clean` would delete the index file
    warns: str = ""  # a warning `search` and `status` print although they succeed
    rebuilds: str = ""  # why `index` replaces the index instead of updating it
    again: str | None = None  # what a second `search` says, if not the same as the first
    remedy: Callable | None = None  # does what the message of a refusing `index` asks for
    seen_by_build: bool = True  # what makes `index` refuse is found before `build` writes


NOT_OURS = "is not a search index this tool wrote"
NOT_A_FILE = "is a symbolic link or not a file; remove or rename it"
RUN_INDEX = "run `avaloqdoc index`"
INCOMPLETE = f"is incomplete or from another version.*{RUN_INDEX}"
IN_USE = "is in use by another avaloqdoc process"
MAY_NOT_WRITE = "cannot write the search index.*check the permissions"
MAY_NOT_REPAIR = "left unfinished by an interrupted build, and this user may not repair it"
WAL = f"was switched to WAL mode by another program.*{RUN_INDEX}"
OTHER_TOKENIZER = "was built with a tokenizer that this Python's SQLite does not have"
SIX_PAGES = r"\(6 pages, tokenizer "

STATES = {
    missing: Expect("no search index at", "missing: run build or index", "", False),
    empty_file: Expect(f"is empty.*{RUN_INDEX}", "not usable: .* is empty", "", True),
    empty_file_and_stale_journal: Expect(
        f"is empty.*{RUN_INDEX}", "not usable: .* is empty", "", True
    ),
    other_schema_version: Expect(INCOMPLETE, "not usable: .*incomplete", "", True),
    foreign_text: Expect(
        f"{NOT_OURS}. Move that file away.*{RUN_INDEX}",
        f"not usable: .*{NOT_OURS}",
        f"exists and {NOT_OURS}; remove or rename it",
        False,
        remedy=move_away,
    ),
    foreign_database: Expect(
        f"{NOT_OURS}. Move that file away",
        f"not usable: .*{NOT_OURS}",
        f"exists and {NOT_OURS}",
        False,
        remedy=move_away,
    ),
    own_index_with_a_damaged_header: Expect(
        f"{NOT_OURS}. Move that file away",
        f"not usable: .*{NOT_OURS}",
        f"exists and {NOT_OURS}",
        False,
        remedy=move_away,
    ),
    symbolic_link: Expect(
        f"cannot read the search index: .*index.sqlite {NOT_A_FILE}",
        f"not usable: .*{NOT_A_FILE}",
        f"cannot write the search index: .*index.sqlite {NOT_A_FILE}",
        False,
        remedy=remove_it,
    ),
    directory: Expect(
        f"cannot read the search index: .*index.sqlite {NOT_A_FILE}",
        f"not usable: .*{NOT_A_FILE}",
        f"cannot write the search index: .*index.sqlite {NOT_A_FILE}",
        False,
        remedy=remove_it,
    ),
    complete: Expect("", SIX_PAGES, "", True),
    marked_only: Expect(INCOMPLETE, "not usable: .*incomplete", "", True),
    killed_while_marking: Expect(
        f"no earlier complete index.*{RUN_INDEX}",
        "not usable: .*unfinished",
        "",
        True,
        again=f"is empty.*{RUN_INDEX}",
    ),
    killed_first_build: Expect(
        f"no earlier complete index.*{RUN_INDEX}",
        "not usable: .*unfinished",
        "",
        True,
        again=INCOMPLETE,
    ),
    killed_update: Expect("", SIX_PAGES, "", True, warns="back at its last complete state"),
    damaged_after_the_header: Expect(
        f"is damaged.*{RUN_INDEX}", "not usable: .*is damaged", "", True, rebuilds="is damaged"
    ),
    damaged_so_that_sqlite_cannot_open_it: Expect(
        f"is damaged.*{RUN_INDEX}", "not usable: .*is damaged", "", True, rebuilds="is damaged"
    ),
    damaged_where_no_search_reads: Expect(
        "", "not usable: .*is damaged", "", True, rebuilds="is damaged"
    ),
    damaged_full_text_data: Expect(
        "",
        "not usable: .*is damaged" if QUICK_CHECK_ASKS_FTS5 else SIX_PAGES,
        "",
        True,
        rebuilds="is damaged",
    ),
    damaged_schema_text: Expect(
        f"is damaged \\(the text of its schema holds bytes that are not UTF-8\\).*{RUN_INDEX}",
        "not usable: .*is damaged",
        "",
        True,
        rebuilds="is damaged",
    ),
    damaged_and_the_journal_of_a_killed_update: Expect(
        f"is damaged.*{RUN_INDEX}", "not usable: .*is damaged", "", True, rebuilds="is damaged"
    ),
    a_table_dropped_by_another_program: Expect(INCOMPLETE, "not usable: .*incomplete", "", True),
    a_row_deleted_by_another_program: Expect(
        "",
        SIX_PAGES,
        "",
        True,
        rebuilds=r"is damaged \(1 rows stand in one of its tables without the other\)",
    ),
    unreadable_file: Expect(
        "cannot read the search index.*check the permissions",
        "not usable: cannot read the search index",
        MAY_NOT_WRITE,
        False,
        remedy=give_permissions,
    ),
    read_only_empty_file: Expect(
        f"is empty.*{RUN_INDEX}",
        "not usable: .* is empty",
        MAY_NOT_WRITE,
        True,
        remedy=give_permissions,
    ),
    write_only_file: Expect(
        "cannot read the search index.*check the permissions",
        "not usable: cannot read the search index",
        MAY_NOT_WRITE,
        False,
        remedy=give_permissions,
    ),
    read_only_file: Expect("", SIX_PAGES, MAY_NOT_WRITE, True, remedy=give_permissions),
    read_only_directory: Expect("", SIX_PAGES, MAY_NOT_WRITE, True, remedy=give_permissions),
    read_only_directory_and_killed_update: Expect(
        MAY_NOT_REPAIR,
        "not usable: .*this user may not repair it",
        MAY_NOT_WRITE,
        True,
        remedy=give_permissions,
    ),
    read_only_file_and_killed_update: Expect(
        MAY_NOT_REPAIR,
        "not usable: .*this user may not repair it",
        MAY_NOT_WRITE,
        True,
        remedy=give_permissions,
    ),
    journal_is_a_directory: Expect(
        f"cannot read the search index: .*index.sqlite-journal {NOT_A_FILE}",
        f"not usable: .*index.sqlite-journal {NOT_A_FILE}",
        f"cannot write the search index: .*index.sqlite-journal {NOT_A_FILE}",
        True,
        remedy=remove_the_journal,
    ),
    journal_is_a_link_to_a_file: Expect(
        f"cannot read the search index: .*index.sqlite-journal {NOT_A_FILE}",
        f"not usable: .*index.sqlite-journal {NOT_A_FILE}",
        f"cannot write the search index: .*index.sqlite-journal {NOT_A_FILE}",
        True,
        remedy=remove_the_journal,
    ),
    journal_is_a_dangling_link: Expect(
        f"cannot read the search index: .*index.sqlite-journal {NOT_A_FILE}",
        f"not usable: .*index.sqlite-journal {NOT_A_FILE}",
        f"cannot write the search index: .*index.sqlite-journal {NOT_A_FILE}",
        True,
        remedy=remove_the_journal,
    ),
    journal_is_a_hard_link: Expect(
        "cannot read the search index: .*index.sqlite-journal has another name \\(a hard link\\)",
        "not usable: .*index.sqlite-journal has another name",
        "cannot write the search index: .*index.sqlite-journal has another name \\(a hard link\\)",
        True,
        remedy=remove_the_journal,
    ),
    unreadable_journal_of_a_killed_update: Expect(
        "cannot read the search index .*index.sqlite-journal, the file SQLite keeps next to "
        "it, is not readable for this user; check the permissions of that file",
        "not usable: cannot read the search index .*index.sqlite-journal",
        "cannot write the search index .*index.sqlite-journal, the file SQLite keeps next to "
        "it, is not readable and writable for this user; check the permissions of that file",
        True,
        remedy=give_permissions,
    ),
    read_only_journal_of_a_killed_update: Expect(
        MAY_NOT_REPAIR,
        "not usable: .*this user may not repair it",
        "cannot write the search index .*index.sqlite-journal, the file SQLite keeps next to "
        "it, is not readable and writable for this user; check the permissions of that file",
        True,
        remedy=give_permissions,
    ),
    wal_mode: Expect(WAL, "not usable: .*WAL mode", "", True),
    wal_mode_with_its_files: Expect(WAL, "not usable: .*WAL mode", "", True),
    wal_file_next_to_a_rollback_mode_index: Expect(
        WAL, "not usable: .*WAL mode", "", True, rebuilds="is damaged"
    ),
    empty_wal_file_next_to_the_index: Expect("", SIX_PAGES, "", True),
    wal_mode_in_a_read_only_directory: Expect(
        WAL, "not usable: .*WAL mode", MAY_NOT_WRITE, True, remedy=give_permissions
    ),
    tokenizer_this_sqlite_lacks: Expect(
        f"{OTHER_TOKENIZER}.*{RUN_INDEX}",
        f"not usable: .*{OTHER_TOKENIZER}",
        "",
        True,
        rebuilds=OTHER_TOKENIZER,
    ),
    tokenizer_this_sqlite_lacks_and_killed_update: Expect(
        f"{OTHER_TOKENIZER}.*{RUN_INDEX}",
        f"not usable: .*{OTHER_TOKENIZER}",
        "",
        True,
        rebuilds=OTHER_TOKENIZER,
    ),
    tokenizer_this_sqlite_lacks_in_wal_mode: Expect(
        WAL, "not usable: .*WAL mode", "", True, rebuilds=OTHER_TOKENIZER
    ),
    held_by_a_writer: Expect(
        IN_USE,
        f"not usable: .*{IN_USE}",
        IN_USE,
        True,
        remedy=let_the_writer_go,
        seen_by_build=False,  # a lock comes and goes; `build` meets it after writing the pages
    ),
}
PERMISSIONS = {
    unreadable_file,
    write_only_file,
    read_only_empty_file,
    read_only_file,
    read_only_directory,
    read_only_directory_and_killed_update,
    read_only_file_and_killed_update,
    unreadable_journal_of_a_killed_update,
    read_only_journal_of_a_killed_update,
    wal_mode_in_a_read_only_directory,
}


def _params():
    for state in STATES:
        marks = [needs_permissions] if state in PERMISSIONS else []
        yield pytest.param(state, id=state.__name__, marks=marks)


@pytest.fixture
def in_state(cfg, monkeypatch, request):
    """A function that puts the index of a fresh output into the state under test."""
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(search, "_BUSY_SECONDS", 0.2)  # not five seconds per locked command
    target = index_path(cfg.output, cfg.search)

    def make():
        if cfg.output.output_dir.exists():
            give_permissions(cfg, target)
            shutil.rmtree(cfg.output.output_dir)
        (cfg.root / "outside.sqlite").unlink(missing_ok=True)
        write_outputs(DOCS, cfg.output, name="N", description="", when="x")
        request.param(cfg, target)
        return cfg, target, STATES[request.param]

    yield make
    while HELD:
        HELD.pop().close()
    if cfg.output.output_dir.exists():
        give_permissions(cfg, target)


def run(argv, capsys):
    capsys.readouterr()
    code = cli.main(argv)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err and "unhandled error" not in captured.err, captured.err
    return code, captured.out, captured.err


def matches(pattern, text):
    return re.search(pattern, " ".join(text.split())) is not None


def check_warning(expect, err):
    if expect.warns:
        assert matches(expect.warns, err), err
    else:
        assert "WARNING" not in err, err


def check_search_works(capsys):
    code, out, err = run(["search", "forever"], capsys)
    assert code == 0 and "1. Prevent Endless Loops" in out, err
    assert "WARNING" not in err


def files_at(target):
    """The index and what lies at the names next to it, to see that nothing was touched."""
    found = {}
    for path in (target, *index_sidecars(target)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        identity = (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ino, info.st_nlink)
        if path.is_symlink() or path.is_dir():
            found[path.name] = ("not a file", identity)
        else:
            try:
                found[path.name] = (path.read_bytes(), identity)
            except OSError:
                found[path.name] = ("unreadable", identity)
    return found


@pytest.mark.parametrize("in_state", list(_params()), indirect=True)
def test_search_in_every_state(in_state, capsys):
    cfg, target, expect = in_state()
    code, out, err = run(["search", "forever"], capsys)
    if code == 0:
        assert matches(expect.search, ""), f"search worked, expected: {expect.search}"
        assert "1. Prevent Endless Loops" in out
        check_warning(expect, err)
    else:
        assert code == 1 and out == ""
        assert expect.search and matches(expect.search, err), err
    # A second search says the same, except where the first one let SQLite undo a killed
    # build: then the warning is gone, or the message is that of the state that is left.
    code, out, err = run(["search", "forever"], capsys)
    again = expect.search if expect.again is None else expect.again
    if again:
        assert code == 1 and out == "" and matches(again, err), err
    else:
        assert code == 0 and "1. Prevent Endless Loops" in out, err
        assert "WARNING" not in err


@pytest.mark.parametrize("in_state", list(_params()), indirect=True)
def test_status_in_every_state(in_state, capsys):
    cfg, target, expect = in_state()
    code, out, err = run(["status"], capsys)
    assert code == 0
    (line,) = [line for line in out.splitlines() if line.startswith("search:")]
    assert matches(expect.status, line), line
    check_warning(expect, err)


@pytest.mark.parametrize("in_state", list(_params()), indirect=True)
def test_index_in_every_state_and_search_after_it(in_state, capsys):
    cfg, target, expect = in_state()
    before = files_at(target)
    code, out, err = run(["index"], capsys)
    if expect.index:
        assert code == 1 and matches(expect.index, err), err
        assert files_at(target) == before, "a refused index must not have been touched"
        assert expect.remedy is not None, "say what the message asks for, so that it is tried"
        expect.remedy(cfg, target)
        code, out, err = run(["index"], capsys)
    assert code == 0, err
    if expect.rebuilds:
        (line,) = [line for line in err.splitlines() if "building it again" in line]
        assert re.search(expect.rebuilds, line), line  # the whole warning on one line
    else:
        assert "building it again" not in err, err
    assert "6 pages" in err
    assert index_state(target)[0] == OWN
    assert all(
        not sidecar.exists() or sidecar.stat().st_size == 0 for sidecar in index_sidecars(target)
    )
    check_search_works(capsys)
    code, out, err = run(["status"], capsys)
    assert "(6 pages, tokenizer " in out
    code, out, err = run(["index"], capsys)  # and a second run has nothing left to do
    assert code == 0 and "0 added, 0 updated, 0 removed, 6 unchanged" in err


@pytest.mark.parametrize("in_state", list(_params()), indirect=True)
def test_rebuild_in_every_state(in_state, capsys):
    cfg, target, expect = in_state()
    before = files_at(target)
    was_own = is_search_index(target)
    code, out, err = run(["index", "--rebuild"], capsys)
    if expect.index:
        assert code == 1 and matches(expect.index, err), err
        assert files_at(target) == before, "a refused rebuild must not have deleted anything"
        return
    assert code == 0, err
    # Built from nothing, whatever was there: an update of a complete index would add no page.
    assert "6 pages (6 added, 0 updated, 0 removed, 0 unchanged), built anew" in err
    assert ("Removed the old search index" in err) == was_own, err
    assert index_state(target)[0] == OWN
    assert not any(sidecar.exists() for sidecar in index_sidecars(target))
    check_search_works(capsys)


@pytest.mark.parametrize("in_state", list(_params()), indirect=True)
def test_the_build_check_and_clean_in_every_state(in_state):
    cfg, target, expect = in_state()
    targets = clean_targets(cfg)
    assert (target in targets) == expect.clean
    for sidecar in index_sidecars(target):  # with the index go the files SQLite left next to it
        regular = sidecar.is_file() and not sidecar.is_symlink()
        assert (sidecar in targets) == (expect.clean and regular), sidecar
    left = dict(left_in_place(cfg))
    state = index_state(target)[0]
    if state in (search.FOREIGN, search.NOT_A_FILE, search.UNREADABLE):
        assert not expect.clean and target in left, left
        assert (
            left[target]
            == {
                search.FOREIGN: "not a search index this tool wrote",
                search.NOT_A_FILE: "a symbolic link or not a file",
                search.UNREADABLE: "not readable for this user",
            }[state]
        )
    else:
        assert target not in left
    for sidecar in index_sidecars(target):
        odd = sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file())
        assert (sidecar in left) == (expect.clean and odd), sidecar
    refused = bool(expect.index) and expect.seen_by_build
    try:
        search.check_index_target(cfg.output, cfg.search)
    except search.OutputError as exc:
        assert refused, exc
    else:
        assert not refused, "build would have written pages before finding out"


@pytest.mark.parametrize("in_state", list(_params()), indirect=True)
def test_build_index_updates_a_changed_page_in_every_state_it_accepts(in_state):
    cfg, target, expect = in_state()
    docs = [*DOCS[1:], doc("new/page", "Brand new", "A unicorn page.")]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    if expect.index:
        with pytest.raises((search.SearchError, search.OutputError), match="search index"):
            build_index(cfg.output, cfg.search)
        return
    stats = build_index(cfg.output, cfg.search)
    assert stats.pages == len(docs)
    with SearchIndex(cfg.output, cfg.search) as index:
        assert [h.file for h in index.search("unicorn").hits] == ["pages/abs/new/page.md"]
        assert not index.has_page("pages/abs/aml/base_parameter_avq-aml_prn.md")


TOKENIZER_STATES = {
    tokenizer_this_sqlite_lacks,
    tokenizer_this_sqlite_lacks_and_killed_update,
    tokenizer_this_sqlite_lacks_in_wal_mode,
}


@pytest.mark.parametrize("in_state", list(_params()), indirect=True)
def test_asking_for_the_tokenizer_touches_nothing_in_every_state(in_state, request):
    """`search` and `status` reach the question "does this SQLite lack the index's tokenizer"
    through their error messages, so asking it must be reading only: no file made where none
    is, no journal of a killed build undone, nothing written next to the index."""
    cfg, target, expect = in_state()
    before = files_at(target)
    error = sqlite3.OperationalError("SQL logic error")  # all that SQLite 3.49 says
    answer = search._lacks_the_tokenizer_of(target, error)
    assert files_at(target) == before
    state = request.node.callspec.params["in_state"]
    # with the journal still there the stored tokenizer cannot be read without writing
    assert answer == (state is tokenizer_this_sqlite_lacks)
    assert state in TOKENIZER_STATES or not answer


@needs_permissions
def test_an_output_directory_that_may_not_be_entered_is_a_message_in_every_command(
    cfg, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    write_outputs(DOCS, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    cfg.output.output_dir.chmod(0o000)
    try:
        code, out, err = run(["search", "forever"], capsys)
        assert code == 1 and matches("cannot read the search index.*check the permissions", err)
        code, out, err = run(["status"], capsys)
        assert code == 0 and "not usable: cannot read the search index" in out
        code, out, err = run(["index"], capsys)
        assert code == 1 and matches("cannot (read|write)", err), err
    finally:
        cfg.output.output_dir.chmod(0o755)


# ── the same table, read on a newer SQLite ──────────────────────────────────

_ONLY_THE_TOKENIZER_STATE = [
    pytest.param(state, id=state.__name__)
    for state in (
        tokenizer_this_sqlite_lacks,
        tokenizer_this_sqlite_lacks_and_killed_update,
        tokenizer_this_sqlite_lacks_in_wal_mode,
    )
]


@pytest.mark.parametrize("in_state", _ONLY_THE_TOKENIZER_STATE, indirect=True)
@pytest.mark.parametrize(
    "command",
    [
        test_search_in_every_state,
        test_status_in_every_state,
        test_index_in_every_state_and_search_after_it,
        test_rebuild_in_every_state,
        test_build_index_updates_a_changed_page_in_every_state_it_accepts,
    ],
    ids=["search", "status", "index", "rebuild", "build"],
)
def test_a_missing_tokenizer_is_recognised_when_sqlite_only_says_sql_logic_error(
    in_state, capsys, monkeypatch, command
):
    """SQLite 3.45 says "no such tokenizer: newtok" for an index built with a tokenizer it
    lacks; SQLite 3.49 says "SQL logic error" (seen on Windows, 2026-10-02, issue #38). The
    tool must not hang its answer on those words: with the words taken away, every command
    still does what the table says for that state."""
    monkeypatch.setattr(search, "_NO_TOKENIZER", "\0 words SQLite never writes")
    wanted = command.__code__.co_varnames[: command.__code__.co_argcount]
    command(*[{"in_state": in_state, "capsys": capsys}[name] for name in wanted])
