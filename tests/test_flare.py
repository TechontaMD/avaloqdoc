import pytest

from avaloqdoc.flare import (
    FlareError,
    TocEntry,
    build_entries,
    clean_name,
    matches_sections,
    normalize_sections,
    parse_toc_chunk,
    parse_toc_root,
)

ROOT_JS = (
    "﻿define({numchunks:2,prefix:'Demo_Chunk',chunkstart:['/A/one.htm','/B/two.htm'],"
    "tree:{n:[{i:0,c:0,n:[{i:1,c:0},{i:2,c:1,n:[{i:3,c:1}]}]},{i:9,c:1}]}});"
)
CHUNK0 = (
    "﻿define({'/Home.htm':{i:[0],t:['Avaloq Documentation'],b:['']},"
    "'/A/one.htm':{i:[1],t:['One'],b:['']},'/A/one.htm#x':{i:[7],t:['One anchor'],b:['']}});"
)
CHUNK1 = (
    "define({'/B/two.htm':{i:[2],t:['Two \\'quoted\\''],b:['']},"
    "'/B/three.htm':{i:[3,8],t:['Three','Three (alias)'],b:['','']},"
    "'https://other.example/x.htm':{i:[9],t:['External'],b:['']}});"
)


def test_parse_root():
    n, prefix, tree = parse_toc_root(ROOT_JS)
    assert (n, prefix) == (2, "Demo_Chunk")
    assert tree["n"][0]["i"] == 0 and tree["n"][0]["n"][1]["n"][0]["i"] == 3


def test_parse_root_rejects_garbage():
    with pytest.raises(FlareError):
        parse_toc_root("var x = 1;")


def test_unescape_js_sequences():
    text = "define({'/P/x.htm':{i:[1],t:['Pre-Processor \\u0026 Config \\'q\\' a\\\\b'],b:['']}});"
    assert parse_toc_chunk(text)[1] == ("/P/x.htm", "Pre-Processor & Config 'q' a\\b")


def test_parse_chunk_handles_escapes_and_multi_index():
    nodes = parse_toc_chunk(CHUNK1)
    assert nodes[2] == ("/B/two.htm", "Two 'quoted'")
    assert nodes[3] == ("/B/three.htm", "Three")
    assert nodes[8] == ("/B/three.htm", "Three (alias)")


def test_build_entries_breadcrumbs_and_dedupe():
    _, _, tree = parse_toc_root(ROOT_JS)
    nodes = {**parse_toc_chunk(CHUNK0), **parse_toc_chunk(CHUNK1)}
    entries = build_entries("https://docs.avaloq.com/abs/ABS_webhelp.htm", tree, nodes)
    by_url = {e.url: e for e in entries}
    assert by_url["https://docs.avaloq.com/abs/Home.htm"].path == []
    assert by_url["https://docs.avaloq.com/abs/A/one.htm"].path == ["Avaloq Documentation"]
    assert by_url["https://docs.avaloq.com/abs/B/three.htm"].path == [
        "Avaloq Documentation",
        "Two 'quoted'",
    ]
    assert by_url["https://other.example/x.htm"].title == "External"
    assert len(entries) == 5  # anchor variant deduped into one.htm


def test_section_filter():
    e = TocEntry(
        url="u", title="SEPA credit transfer", path=["Avaloq Documentation", "Payments", "SEPA"]
    )
    assert matches_sections(e, [])
    assert matches_sections(e, normalize_sections(["payments"]))
    assert matches_sections(e, normalize_sections(["SEPA credit transfer"]))
    assert not matches_sections(e, normalize_sections(["Lending"]))
    assert normalize_sections([" ABR/S ", "abr/s"]) == ["abr/s"]
    with pytest.raises(FlareError):
        normalize_sections([""])


def test_section_path_filter():
    e = TocEntry(
        url="u",
        title="Overview",
        path=[
            "Avaloq Core",
            "Technology",
            "APIs",
            "AMI Web Services",
            "Containerized Architecture",
        ],
    )
    other = TocEntry(
        url="v",
        title="Overview",
        path=["Avaloq Core", "Platform Services", "Containerized Architecture"],
    )
    want = normalize_sections(["Technology > APIs > AMI Web Services > Containerized Architecture"])
    assert want == ["technology > apis > ami web services > containerized architecture"]
    assert matches_sections(e, want)
    assert not matches_sections(other, want)  # same leaf name, different parents
    # Path may start below the manual name and may end on the topic title.
    assert matches_sections(e, normalize_sections(["APIs>AMI Web Services"]))
    assert matches_sections(e, normalize_sections(["Containerized Architecture > Overview"]))
    # Levels must be consecutive and in order.
    assert not matches_sections(e, normalize_sections(["Technology > AMI Web Services"]))
    assert not matches_sections(e, normalize_sections(["APIs > Technology"]))
    # Plain names still match any single level; empty levels are dropped.
    assert matches_sections(other, normalize_sections(["containerized architecture"]))
    for bad in ("Technology > ", " > APIs", "A >> B"):
        with pytest.raises(FlareError, match="empty"):
            normalize_sections([bad])


# --- TOC names as plain text (decision D3, 2026-09-30) ----------------------------------------


def test_clean_name_folds_invisible_characters():
    assert clean_name("Lending &\u00a0Credit") == "Lending & Credit"
    assert clean_name("Client Relationship Management\u200b") == "Client Relationship Management"
    assert clean_name("  a \u2003\tb  ") == "a b"
    assert clean_name("\u200b\ufeff") == ""
    assert clean_name("ABR/S") == "ABR/S" and clean_name("Zürich") == "Zürich"
    assert clean_name("a\u3000b\u2028c\x85d\x0be") == "a b c d e"  # ideographic space, breaks
    assert clean_name("soft\u00adhyphen \u200eLTR\u2060 \u061cALM") == "softhyphen LTR ALM"
    assert clean_name("a\x1cb\x1fc") == "a b c"  # separator controls are breaks
    for text in ("Lending &\u00a0Credit\u200b", "  x\u2028y ", "\u4e2d\u6587", ""):
        assert clean_name(clean_name(text)) == clean_name(text)  # folding twice changes nothing


@pytest.mark.parametrize(
    "visible",
    [
        "a\u1680b",  # OGHAM SPACE MARK is drawn as a stroke
        "\u0600123",  # ARABIC NUMBER SIGN
        "\U0001f468\u200d\U0001f469\u200d\U0001f467",  # family emoji, joined by ZWJ
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",  # Persian with ZWNJ
        "e\u0301 na\u00efve \u2011 caf\u00e9",  # combining mark, non-breaking hyphen
        "\u4e2d\u6587 \u65e5\u672c\u8a9e",
    ],
)
def test_clean_name_never_changes_a_character_that_is_drawn(visible):
    assert clean_name(visible) == visible


def test_toc_titles_are_cleaned_when_parsed():
    text = "define({'/L/x.htm':{i:[1],t:['Lending \\u0026\\u00a0Credit\\u200b'],b:['']}});"
    assert parse_toc_chunk(text)[1] == ("/L/x.htm", "Lending & Credit")
    # a title of only invisible characters falls back to the path instead of becoming ""
    blank = "define({'/L/y.htm':{i:[2],t:['\\u200b'],b:['']}});"
    assert parse_toc_chunk(blank)[2] == ("/L/y.htm", "/L/y.htm")


def test_section_filter_matches_names_with_invisible_characters():
    """A manifest written before the fix still holds the unfolded names."""
    e = TocEntry(url="u", title="Loans", path=["Lending &\u00a0Credit", "Mortgages\u200b"])
    assert matches_sections(e, normalize_sections(["Lending & Credit"]))
    assert matches_sections(e, normalize_sections(["lending & credit > mortgages"]))
    assert matches_sections(e, normalize_sections(["Lending &\u00a0Credit"]))
    assert normalize_sections(["Lending &\u00a0Credit", "lending & credit"]) == ["lending & credit"]
    with pytest.raises(FlareError):
        normalize_sections(["Payments > \u200b"])
