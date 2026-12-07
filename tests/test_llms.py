import re
from dataclasses import replace

import pytest

from avaloqdoc.extract import Document
from avaloqdoc.llms import (
    OutputError,
    index_files,
    plan_indexes,
    prune_empty_dirs,
    render_index,
    section_for,
    slug_for,
    write_outputs,
)


def test_slug_for():
    assert slug_for("https://docs.avaloq.com/") == "index"
    assert slug_for("https://docs.avaloq.com/Core/Orders.html") == "core/orders"
    assert slug_for("https://docs.avaloq.com/core/index.html") == "core"
    a = slug_for("https://d/p?x=1")
    b = slug_for("https://d/p?x=2")
    assert a != b and a.startswith("p-")


def test_section_prefers_breadcrumb_then_path():
    d = Document(url="https://d/core/x.html", title="X", markdown="", breadcrumbs=["Home", "Core"])
    assert section_for(d) == "Core"
    d2 = Document(url="https://d/api-ref/x.html", title="X", markdown="")
    assert section_for(d2) == "Api Ref"


def test_section_skip_and_depth():
    d = Document(
        url="https://d/x",
        title="X",
        markdown="",
        breadcrumbs=["Avaloq Documentation", "Payments", "SEPA", "Leaf"],
    )
    assert section_for(d, ("Avaloq Documentation",), 2) == "Payments / SEPA"
    assert section_for(d, (), 1) == "Avaloq Documentation"


def test_write_outputs_and_stale_cleanup(cfg):
    docs = [
        Document(
            url="https://d/a/one.html", title="One", markdown="Body one\n", summary="Body one"
        ),
        Document(
            url="https://d/b/two.html",
            title="Two",
            markdown="Body two\n",
            breadcrumbs=["Home", "B"],
        ),
    ]
    pages = cfg.output.output_dir / cfg.output.pages_dir
    pages.mkdir(parents=True)
    stale = pages / "old.md"
    stale.write_text("old", encoding="utf-8")

    index = write_outputs(docs, cfg.output, name="N", description="D", when="2026-09-14")
    text = index.read_text(encoding="utf-8")
    assert text.startswith("# N\n\n> D\n")
    assert "## A" in text and "## B" in text
    assert "- [One](pages/a/one.md): Body one" in text
    assert "- [Two](pages/b/two.md)\n" in text
    assert (
        (pages / "a/one.md")
        .read_text(encoding="utf-8")
        .startswith("# One\n\nSource: https://d/a/one.html\n")
    )
    assert not stale.exists()
    assert not (cfg.output.output_dir / "llms-full.txt").exists()  # off by default
    assert [p.name for p in cfg.output.output_dir.iterdir() if p.is_file()] == ["llms.txt"]


def test_render_index_link_base(cfg):
    from dataclasses import replace

    out = replace(cfg.output, link_base="https://intranet/docs/")
    d = Document(url="https://d/x.html", title="X", markdown="")
    text = render_index("N", "", [(d, "x")], out, "2026-09-14")
    assert "(https://intranet/docs/pages/x.md)" in text


# --- index size cap (issue #10): an index over the cap is split by breadcrumb level -----------


def _d(url, title, crumbs=()):
    return Document(url=url, title=title, markdown="Body\n", breadcrumbs=list(crumbs), summary="S")


def _entries(text):
    return [ln for ln in text.splitlines() if ln.startswith("- [")]


def _tree_docs():
    return [
        _d("https://d/a/1.htm", "A one", ["Home", "A"]),
        _d("https://d/a/2.htm", "A two", ["Home", "A", "Deep"]),
        _d("https://d/b/b.htm", "B landing", ["Home", "B"]),
        _d("https://d/b/1.htm", "B1 one", ["Home", "B", "B1"]),
        _d("https://d/b/2.htm", "B1 two", ["Home", "B", "B1"]),
        _d("https://d/b/3.htm", "B2 one", ["Home", "B", "B2"]),
        _d("https://d/b/4.htm", "B2 two", ["Home", "B", "B2", "Leaf"]),
        _d("https://d/misc/loose.htm", "Loose"),
    ]


def _write(cfg, docs, **out):
    out_cfg = replace(cfg.output, **out)
    write_outputs(docs, out_cfg, name="N", description="D", when="2026-09-30")
    root = out_cfg.output_dir
    found = sorted(p for p in root.rglob("llms.txt") if p.is_file())
    return root, {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in found}


def test_output_under_the_cap_is_one_index_exactly_as_before(cfg):
    docs = _tree_docs()
    root, files = _write(cfg, docs, index_max_entries=8)
    assert list(files) == ["llms.txt"]
    entries = [(d, slug_for(d.url)) for d in docs]
    assert files["llms.txt"] == render_index("N", "D", entries, cfg.output, "2026-09-30")
    assert "## A\n" in files["llms.txt"] and "## Misc\n" in files["llms.txt"]


def test_index_over_the_cap_is_split_by_breadcrumb_level(cfg):
    root, files = _write(cfg, _tree_docs(), index_max_entries=3)
    assert list(files) == ["a/llms.txt", "b/b1/llms.txt", "b/b2/llms.txt", "b/llms.txt", "llms.txt"]
    assert all(len(_entries(text)) <= 3 for text in files.values())

    top = files["llms.txt"]
    assert "Generated 2026-09-30 from 8 pages. The pages are listed in 5 index files" in top
    assert "- [A](a/llms.txt): index of 2 pages" in top
    # a split index tells its reader what to do when the section names do not settle it
    assert "do not guess: search every index below this one" in top
    assert "files named llms.txt in this directory and in its sub-directories" in top
    assert "do not guess" not in files["a/llms.txt"]  # a page list has nothing below it
    assert "- [B](b/llms.txt): index of 5 pages" in top
    assert top.index("## Sections") < top.index("## Misc")  # the page without breadcrumbs stays
    assert "- [Loose](pages/misc/loose.md): S" in top and "A one" not in top

    a = files["a/llms.txt"]
    assert a.startswith("# N: A\n")
    assert "Index of the 2 pages under A." in a and "[one level up](../llms.txt)" in a
    assert "- [A one](../pages/a/1.md): S" in a
    assert a.index("## A\n") < a.index("## Deep\n")  # the section's own pages come first

    b = files["b/llms.txt"]  # 5 pages > 3: split again, its landing page stays with it
    assert "do not guess: search every index below this one" in b  # also below the top level
    assert "## Sections\n\n- [B1](b1/llms.txt): index of 2 pages\n- [B2](b2/llms.txt)" in b
    assert "- [B1](b1/llms.txt): index of 2 pages" in b and "- [B2](b2/llms.txt)" in b
    assert "- [B landing](../pages/b/b.md): S" in b and "B1 one" not in b

    b2 = files["b/b2/llms.txt"]
    assert b2.startswith("# N: B > B2\n") and "[one level up](../llms.txt)" in b2
    assert "- [B2 one](../../pages/b/3.md): S" in b2 and "## Leaf\n" in b2


def test_every_page_is_listed_exactly_once_across_the_split(cfg):
    docs = [
        _d(f"https://d/{a}/{b}/{i}.htm", f"T{a}{b}{i}", ["Home", f"S{a}", f"U{b}"])
        for a in range(4)
        for b in range(5)
        for i in range(7)
    ]
    out = replace(cfg.output, index_max_entries=20)
    plan = plan_indexes([(d, slug_for(d.url)) for d in docs], out)
    assert max(f.entries for f in plan) <= 20
    listed = [slug for f in plan for _, slug in f.pages]
    assert sorted(listed) == sorted(slug_for(d.url) for d in docs)
    assert len(plan) == 1 + 4 + 4 * 5  # top, 4 sections of 35 pages (split), 20 leaves of 7


def test_level_without_subsections_is_written_whole_and_warned_about(cfg, caplog):
    docs = [_d(f"https://d/a/{i}.htm", f"T{i}", ["Home", "A"]) for i in range(5)]
    with caplog.at_level("WARNING"):
        root, files = _write(cfg, docs, index_max_entries=3)
    assert list(files) == ["a/llms.txt", "llms.txt"]
    assert len(_entries(files["a/llms.txt"])) == 5
    assert "a/llms.txt has 5 entries, over the cap of 3" in caplog.text


def test_cap_zero_never_splits(cfg):
    root, files = _write(cfg, _tree_docs(), index_max_entries=0)
    assert list(files) == ["llms.txt"] and len(_entries(files["llms.txt"])) == 8


def test_section_directory_names_are_plain_distinct_and_avoid_the_pages_dir(cfg):
    docs = [
        _d("https://d/1.htm", "One", ["ABR/S"]),
        _d("https://d/2.htm", "Two", ["Lending & Credit"]),
        _d("https://d/3.htm", "Three", ["Pages"]),
        _d("https://d/4.htm", "Four", ["A B"]),
        _d("https://d/5.htm", "Five", ["A-B"]),
    ]
    root, files = _write(cfg, docs, index_max_entries=2)
    dirs = sorted(name.split("/")[0] for name in files if "/" in name)
    assert "abr-s" in dirs and "lending-credit" in dirs and "a-b" in dirs
    assert len(dirs) == 5 and "pages" not in dirs
    assert sum(d.startswith("pages-") for d in dirs) == 1  # not inside the page files' directory
    assert sum(d.startswith("a-b") for d in dirs) == 2  # "A B" and "A-B" do not share a file


def test_split_index_links_are_absolute_with_a_link_base(cfg):
    root, files = _write(cfg, _tree_docs(), index_max_entries=3, link_base="https://i/docs/")
    assert "- [B](https://i/docs/b/llms.txt)" in files["llms.txt"]
    assert "(https://i/docs/pages/b/3.md)" in files["b/b2/llms.txt"]
    assert "[one level up](https://i/docs/b/llms.txt)" in files["b/b2/llms.txt"]


def test_stale_section_indexes_are_removed_but_nothing_else(cfg):
    root, files = _write(cfg, _tree_docs(), index_max_entries=3)
    keep = root / "b" / "notes.txt"
    keep.write_text("mine", encoding="utf-8")
    page_named_index = root / cfg.output.pages_dir / "llms.txt"
    page_named_index.write_text("not an index of ours", encoding="utf-8")
    root, files = _write(cfg, _tree_docs(), index_max_entries=0)
    assert list(files) == ["llms.txt", f"{cfg.output.pages_dir}/llms.txt"]
    assert not (root / "a").exists() and not (root / "b" / "b1").exists()
    assert (
        keep.read_text(encoding="utf-8") == "mine"
    )  # a directory with other content is left alone
    assert (root / cfg.output.pages_dir / "a" / "1.md").exists()


def test_full_file_is_removed_once_write_full_is_off(cfg):
    docs = _tree_docs()
    root, _ = _write(cfg, docs, write_full=True)
    assert (root / "llms-full.txt").exists()
    root, _ = _write(cfg, docs, write_full=False)
    assert not (root / "llms-full.txt").exists()


def test_long_index_tells_its_reader_to_search_it(cfg):
    """More entries than one file read returns (about 200): say so at the top of the file."""
    docs = [_d(f"https://d/a/{i}.htm", f"T{i:03d}", ["Home", "A"]) for i in range(201)]
    docs += [_d(f"https://d/b/{i}.htm", f"U{i:03d}", ["Home", "B"]) for i in range(200)]
    root, files = _write(cfg, docs, index_max_entries=300)
    long, short = files["a/llms.txt"], files["b/llms.txt"]
    assert "This file is long: 201 entries. Do not read it from top to bottom" in long
    assert "Search it for a word from your question instead." in long
    assert long.index("This file is long") < long.index("## A\n")  # before the first entry
    assert "This file is long" not in short  # 200 entries fit one read
    assert "This file is long" not in files["llms.txt"]  # two section links


# --- findings of the independent review, 2026-09-30 ------------------------------------------

LINK = re.compile(r"^- \[.*?\]\((\S+?)\)(?::|$)", re.M)


def _links(root, files):
    """(index file, link target resolved from that file's directory) for every entry."""
    found = []
    for name, text in files.items():
        for target in LINK.findall(text):
            found.append((name, ((root / name).parent / target).resolve()))
    return found


def test_single_file_index_is_the_old_format_to_the_byte(cfg):
    """Frozen text of the format before the index was split (commit 8d1216b)."""
    docs = [
        _d("https://d/a/1.htm", "Setup", ["Home", "A"]),
        _d("https://d/a/2.htm", "setup"),  # same title apart from case, no breadcrumb
        _d("https://d/b/3.htm", "Intro", ["Home", "b", "Deep"]),
        _d("https://d/b/4.htm", "Intro", ["Home", "B"]),  # heading that differs only in case
        Document(url="https://d/c/5.htm", title="No summary", markdown="x\n", breadcrumbs=["A"]),
    ]
    root, files = _write(cfg, docs)
    assert list(files) == ["llms.txt"]
    assert files["llms.txt"] == (
        "# N\n\n> D\n\n"
        "Generated 2026-09-30 from 5 pages. Each link is a Markdown rendering of one "
        "documentation page; the original URL is recorded at the top of every page.\n\n"
        "## A\n\n"
        "- [No summary](pages/c/5.md)\n"
        "- [Setup](pages/a/1.md): S\n"
        "- [setup](pages/a/2.md): S\n\n"
        "## b\n\n- [Intro](pages/b/3.md): S\n\n"
        "## B\n\n- [Intro](pages/b/4.md): S\n"
    )


def test_pages_with_the_same_title_keep_their_input_order_in_every_index(cfg):
    docs = [
        _d("https://d/a/x1.htm", "Intro", ["Home", "A", "X"]),
        _d("https://d/a/x2.htm", "Intro", ["Home", "A"]),
        _d("https://d/a/x3.htm", "intro", ["Home", "A", "X"]),
    ]
    root, files = _write(cfg, docs)
    order = [ln.split("(")[1].split(")")[0] for ln in _entries(files["llms.txt"])]
    assert order == ["pages/a/x1.md", "pages/a/x2.md", "pages/a/x3.md"]
    root, files = _write(
        cfg, [*docs, _d("https://d/b/1.htm", "B", ["Home", "B"])], index_max_entries=3
    )
    order = [ln.split("(")[1].split(")")[0] for ln in _entries(files["a/llms.txt"])]
    assert order == ["../pages/a/x2.md", "../pages/a/x1.md", "../pages/a/x3.md"]  # own page first


@pytest.mark.parametrize("link_base", ["", "https://i/docs"])
def test_written_indexes_list_every_page_once_and_every_link_resolves(cfg, link_base):
    # 3 sections x 4 sub-sections; pages sit at the section, the sub-section and one level below
    docs = [
        _d(
            f"https://d/{a}/{b}/{i}.htm",
            f"T{a}{b}{i}",
            ["Home", f"S{a}", f"U{b}", "V"][: 2 + (i % 3)],
        )
        for a in range(3)
        for b in range(4)
        for i in range(6)
    ]
    root, files = _write(cfg, docs, index_max_entries=12, link_base=link_base)
    assert len(files) == 1 + 3 + 12 and all(len(_entries(t)) <= 12 for t in files.values())
    pages_root = root / cfg.output.pages_dir
    if link_base:
        targets = [t for text in files.values() for t in LINK.findall(text)]
        assert all(t.startswith("https://i/docs/") for t in targets)
        resolved = [root / t[len("https://i/docs/") :] for t in targets]
    else:
        resolved = [target for _name, target in _links(root, files)]
    assert all(path.is_file() for path in resolved)  # pages and child indexes exist
    page_links = [p for p in resolved if pages_root.resolve() in p.resolve().parents]
    assert sorted(p.resolve() for p in page_links) == sorted(
        (pages_root / f"{slug_for(d.url)}.md").resolve() for d in docs
    )
    for name, text in files.items():  # "one level up" points at the parent index
        if name != "llms.txt" and not link_base:
            up = re.search(r"\[one level up\]\((\S+?)\)", text).group(1)
            assert ((root / name).parent / up).resolve() == (root / name).parent.parent / "llms.txt"


def test_section_names_without_ascii_letters_get_a_directory_of_their_own(cfg):
    docs = [
        _d("https://d/1.htm", "One", ["&"]),
        _d("https://d/2.htm", "Two", ["\u4e2d\u6587"]),
        _d("https://d/3.htm", "Three", ["Plain"]),
    ]
    root, files = _write(cfg, docs, index_max_entries=2)
    dirs = sorted(name.split("/")[0] for name in files if "/" in name)
    assert len(dirs) == 3 and "plain" in dirs and "section" in dirs
    assert sum(d.startswith("section-") for d in dirs) == 1 and "" not in dirs
    assert files["llms.txt"].startswith("# N\n") and "## Sections" in files["llms.txt"]


def test_section_directories_never_collide_and_never_use_a_reserved_name(cfg):
    clash = "a-b-" + __import__("hashlib").sha1(b"a~b").hexdigest()[:6]  # the suffix "a~b" gets
    names = ["a b", clash, "a~b", "CON", "nul.", "Aux ", "LPT1", "com1", "Pages"]
    docs = [
        _d(f"https://d/{i}/{j}.htm", f"T{i}{j}", [n]) for i, n in enumerate(names) for j in (0, 1)
    ]
    for pages_dir in ("pages", "Pages", "./pages", "pages/sub"):
        out = replace(cfg.output, index_max_entries=2, pages_dir=pages_dir)
        plan = plan_indexes([(d, slug_for(d.url)) for d in docs], out)
        dirs = [f.dirs[0] for f in plan if f.dirs]
        assert len(dirs) == len(names) == len(set(dirs)), (pages_dir, dirs)
        assert not set(dirs) & {"con", "nul", "aux", "lpt1", "com1", "pages"}, (pages_dir, dirs)
        assert sorted(slug for f in plan for _d2, slug in f.pages) == sorted(
            slug_for(d.url) for d in docs
        )


def test_section_directories_do_not_depend_on_the_order_of_the_input(cfg):
    import random

    docs = _tree_docs() + [
        _d(f"https://d/x/{i}.htm", f"X{i}", [n]) for i, n in enumerate(["A B", "A-B", "a b"])
    ]
    out = replace(cfg.output, index_max_entries=3)
    first = {f.path: f.dirs for f in plan_indexes([(d, slug_for(d.url)) for d in docs], out)}
    for seed in range(5):
        shuffled = docs[:]
        random.Random(seed).shuffle(shuffled)
        again = {
            f.path: f.dirs for f in plan_indexes([(d, slug_for(d.url)) for d in shuffled], out)
        }
        assert again == first


def test_search_note_counts_section_links_as_entries(cfg):
    docs = [_d(f"https://d/s{i}/p.htm", f"P{i}", [f"S{i:03d}", "Sub"]) for i in range(150)]
    docs += [_d(f"https://d/s{i}/q.htm", f"Q{i}", [f"S{i:03d}", "Sub"]) for i in range(150)]
    docs += [_d(f"https://d/top/{i}.htm", f"Top{i}") for i in range(60)]
    root, files = _write(cfg, docs, index_max_entries=250)
    top = files["llms.txt"]  # 150 section links + 60 pages = 210 entries
    assert len(_entries(top)) == 210 and "This file is long: 210 entries." in top


def test_split_level_over_the_cap_says_so_truthfully(cfg, caplog):
    docs = [_d(f"https://d/{n}/{i}.htm", f"{n}{i}", [n]) for n in "ABC" for i in (0, 1)]
    with caplog.at_level("WARNING"):
        root, files = _write(cfg, docs, index_max_entries=2)
    assert len(_entries(files["llms.txt"])) == 3  # three section links, cap 2
    assert (
        "llms.txt has 3 entries, over the cap of 2: its sections and the pages directly"
        in caplog.text
    )
    assert "no sub-sections" not in caplog.text
    assert "at most" not in files["llms.txt"]  # the promise would be false
    assert "The pages are listed in 4 index files." in files["llms.txt"]


def test_no_warning_when_an_index_holds_exactly_the_cap(cfg, caplog):
    docs = [_d(f"https://d/{n}/{i}.htm", f"{n}{i}", [n]) for n in "AB" for i in (0, 1)]
    with caplog.at_level("WARNING"):
        root, files = _write(cfg, docs, index_max_entries=2)
    assert caplog.text == "" and "of at most 2 entries each" in files["llms.txt"]


def test_build_touches_only_index_files_it_wrote_itself(cfg, tmp_path):
    root, files = _write(cfg, _tree_docs(), index_max_entries=3)
    mine = root / "notes" / "llms.txt"  # a file of the same name that is not an index
    mine.parent.mkdir()
    mine.write_text("MINE", encoding="utf-8")
    folder = root / "keep" / "llms.txt"  # a directory of that name
    folder.mkdir(parents=True)
    (folder / "important.dat").write_text("x", encoding="utf-8")

    found = index_files(replace(cfg.output, index_max_entries=3))
    assert mine not in found and folder not in found
    assert {p.relative_to(root).as_posix() for p in found} == set(files)

    _write(cfg, _tree_docs(), index_max_entries=0)  # every section index is now stale
    assert (
        mine.read_text(encoding="utf-8") == "MINE"
        and (folder / "important.dat").read_text(encoding="utf-8") == "x"
    )
    assert not (root / "a").exists() and not (root / "b").exists()


def test_build_leaves_a_symbolic_link_named_like_an_index_alone(cfg, tmp_path):
    """Kept apart from the test above: where symbolic links cannot be made this one is
    skipped, and the checks above must still run."""
    root, files = _write(cfg, _tree_docs(), index_max_entries=3)
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("# N\n\nGenerated 2026-09-30 from 1 pages.\n", encoding="utf-8")
    link = root / "linked" / "llms.txt"  # a link, even to something that looks generated
    link.parent.mkdir()
    link.symlink_to(elsewhere)

    found = index_files(replace(cfg.output, index_max_entries=3))
    assert link not in found
    assert {p.relative_to(root).as_posix() for p in found} == set(files)

    _write(cfg, _tree_docs(), index_max_entries=0)  # every section index is now stale
    assert link.is_symlink() and elsewhere.read_text(encoding="utf-8").startswith("# N")
    assert not (root / "a").exists() and not (root / "b").exists()


def test_section_index_is_never_written_through_a_symbolic_link(cfg, tmp_path):
    out = replace(cfg.output, index_max_entries=3)
    out.output_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "llms.txt").write_text("PRECIOUS", encoding="utf-8")
    (out.output_dir / "a").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OutputError, match="symbolic link"):
        write_outputs(_tree_docs(), out, name="N", description="D", when="w")
    assert (outside / "llms.txt").read_text(encoding="utf-8") == "PRECIOUS"
    assert sorted(p.name for p in out.output_dir.iterdir()) == ["a"]  # nothing was written


def test_section_index_is_never_written_over_a_directory_or_a_file(cfg):
    out = replace(cfg.output, index_max_entries=3)
    (out.output_dir / "a" / "llms.txt").mkdir(parents=True)
    with pytest.raises(OutputError, match="directory"):
        write_outputs(_tree_docs(), out, name="N", description="D", when="w")
    out2 = replace(out, output_dir=out.output_dir.parent / "o2")
    out2.output_dir.mkdir()
    (out2.output_dir / "b").write_text(
        "a file where the section directory should be", encoding="utf-8"
    )
    with pytest.raises(OutputError, match="not a directory"):
        write_outputs(_tree_docs(), out2, name="N", description="D", when="w")


def test_pages_next_to_the_index_still_link_and_clean_up(cfg):
    """`pages_dir: ""` puts the page files directly under output/."""
    root, files = _write(cfg, _tree_docs(), index_max_entries=3, pages_dir="")
    assert "- [Loose](misc/loose.md): S" in files["llms.txt"]
    assert "- [A one](../a/1.md): S" in files["a/llms.txt"]
    assert all(target.is_file() for _n, target in _links(root, files))
    root, files = _write(cfg, _tree_docs(), index_max_entries=0, pages_dir="")
    assert list(files) == ["llms.txt"]  # the section indexes of the first build are gone
    assert (root / "a" / "1.md").exists()


def test_prune_empty_dirs_stops_at_the_boundary(tmp_path):
    stop = tmp_path / "output"
    deep = stop / "a" / "b" / "c"
    deep.mkdir(parents=True)
    prune_empty_dirs(deep, stop)
    assert stop.is_dir() and not (stop / "a").exists()  # emptied up to, not including, stop
    prune_empty_dirs(stop, stop)
    assert stop.is_dir()
    prune_empty_dirs(tmp_path, stop)  # above the boundary: nothing happens
    assert stop.is_dir() and tmp_path.is_dir()
    other = tmp_path / "elsewhere" / "x"
    other.mkdir(parents=True)
    prune_empty_dirs(other, stop)  # outside the boundary: nothing happens
    assert other.is_dir()
    kept = stop / "k" / "sub"
    kept.mkdir(parents=True)
    (stop / "k" / "file.txt").write_text("x", encoding="utf-8")
    prune_empty_dirs(kept, stop)
    assert not kept.exists() and (stop / "k" / "file.txt").exists()


# --- second review round, 2026-09-30 ----------------------------------------------------------


def test_build_does_not_delete_its_own_files_when_a_directory_is_spelled_differently(cfg):
    """On macOS and Windows `output/S0` and `output/s0` are one directory."""
    docs = [_d(f"https://d/{s}/{i}.htm", f"{s}{i}", [s]) for s in ("S0", "S1") for i in range(3)]
    out = replace(cfg.output, index_max_entries=2)
    (out.output_dir / "S0").mkdir(parents=True)  # exists already, in upper case
    (out.output_dir / "S0" / "user.txt").write_text("mine", encoding="utf-8")
    (out.output_dir / out.pages_dir / "S0").mkdir(parents=True)  # same for a pages directory
    write_outputs(docs, out, name="N", description="D", when="2026-09-30")
    top = (out.output_dir / "llms.txt").read_text(encoding="utf-8")
    for target in LINK.findall(top):
        assert (out.output_dir / target).is_file(), target  # every linked section index exists
    assert (out.output_dir / "s1" / "llms.txt").is_file()
    written = [p for p in (out.output_dir / out.pages_dir).rglob("*.md")]
    assert len(written) == 6  # no page was deleted as "stale"
    assert (out.output_dir / "S0" / "user.txt").read_text(encoding="utf-8") == "mine"


def test_generated_indexes_are_recognised_whatever_the_date_text_or_heading_length(cfg):
    long_name = "Section " + "x" * 5000
    docs = [
        _d(f"https://d/{i}/{j}.htm", f"T{i}{j}", [n])
        for i, n in enumerate([long_name, "B"])
        for j in (0, 1)
    ]
    out = replace(cfg.output, index_max_entries=2)
    write_outputs(docs, out, name="N", description="D " * 300, when="2026-09-30 07:00 UTC")
    found = index_files(out)
    assert len(found) == 3  # the top-level file and both section indexes
    write_outputs(docs, out, name="N", description="", when="")  # no date text at all
    assert len(index_files(out)) == 3
    write_outputs(docs, replace(out, index_max_entries=0), name="N", description="D", when="w")
    assert [p.name for p in index_files(out)] == ["llms.txt"] and len(index_files(out)) == 1


def test_top_level_index_is_never_written_through_a_link(cfg, tmp_path):
    out = cfg.output
    out.output_dir.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("PRECIOUS", encoding="utf-8")
    (out.output_dir / "llms.txt").symlink_to(victim)
    with pytest.raises(OutputError, match="symbolic link"):
        write_outputs(_tree_docs(), out, name="N", description="D", when="w")
    assert (
        victim.read_text(encoding="utf-8") == "PRECIOUS"
        and not (out.output_dir / out.pages_dir).exists()
    )


def test_top_level_index_is_never_written_over_a_directory(cfg, tmp_path):
    out2 = replace(cfg.output, output_dir=tmp_path / "o2")
    (out2.output_dir / "llms.txt").mkdir(parents=True)
    with pytest.raises(OutputError, match="directory"):
        write_outputs(_tree_docs(), out2, name="N", description="D", when="w")
    assert not (out2.output_dir / out2.pages_dir).exists()  # nothing was written first
