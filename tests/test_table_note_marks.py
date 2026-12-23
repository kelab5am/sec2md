"""A raised note mark in a cell of its own belongs to the figure on its left.

Without its raised type "(1)" behind "(88)" reads as a figure, a loss of 1. All tables here
are made up.
"""

import json
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from sec2md.table_completeness import check_tables
from sec2md.table_parser import TableParser

RAISED = [
    "<sup>({})</sup>",
    '<span style="font-size:6.5pt;position:relative;top:-3.5pt;vertical-align:baseline">({})</span>',
    '<font style="font-size:7pt;vertical-align:super">({})</font>',
    '<div style="font-size:85%;vertical-align:top;display:inline">({})</div>',
]


def _row(*cells):
    """One source row from texts and (width, text) pairs."""

    pairs = [cell if isinstance(cell, tuple) else (1, cell) for cell in cells]
    return "<tr>" + "".join(f'<td colspan="{width}">{text}</td>' for width, text in pairs) + "</tr>"


def _lines(*rows):
    table = BeautifulSoup(f"<table>{''.join(rows)}</table>", "lxml").find("table")
    return [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in TableParser(table).md().splitlines()
        if "---" not in line
    ]


@pytest.mark.parametrize("raised", RAISED)
def test_a_raised_mark_joins_the_loss_on_its_left(raised):
    lines = _lines(
        _row("", (2, "Assets"), "", (2, "Netted"), "", (2, "Net")),
        _row("Swaps", "$", "365", "", "$", "( 88 )", raised.format(1), "$", "277"),
        _row("Options", "$", "40", "", "$", "( 12 )", "", "$", "28"),
    )
    assert lines == [
        ["", "Assets", "Netted", "Net"],
        ["Swaps", "$ 365", "$ ( 88 ) (1)", "$ 277"],
        ["Options", "$ 40", "$ ( 12 )", "$ 28"],
    ]


def test_a_raised_mark_joins_a_loss_whose_bracket_has_a_cell_of_its_own():
    lines = _lines(
        _row("", (3, "Shops"), (2, "Media")),
        _row("Costs", "(103,900", ")", "<sup>(1)</sup>", "(2,200", ")"),
        _row("Taxes", "(1,100", ")", "", "(300", ")"),
    )
    assert lines[1] == ["Costs", "(103,900) (1)", "(2,200)"]


def test_a_raised_mark_joins_a_plain_figure_and_a_percentage():
    lines = _lines(
        _row("", (2, "Shops"), (3, "Growth")),
        _row("Result", "41,000", "<sup>(2)</sup>\xa0\u200b", "12", "%", "<sup>(3)</sup>"),
        _row("Other", "38,000", "", "7", "%", ""),
    )
    assert lines[1:] == [["Result", "41,000 (2)", "12 % (3)"], ["Other", "38,000", "7 %"]]


def test_a_loss_in_normal_type_stays_a_figure():
    lines = _lines(
        _row("", "Shops", "Cloud"),
        _row("Result", "41,000", "(1)"),
        _row("Other", "38,000", "(350)"),
    )
    assert lines[1] == ["Result", "41,000", "(1)"]


def test_a_partly_raised_cell_is_not_a_note_mark():
    lines = _lines(
        _row("", "Shops", "Cloud"),
        _row("Result", "41,000", "(1<sup>)</sup>"),
        _row("Other", "38,000", "(350)"),
    )
    assert lines[1][:2] == ["Result", "41,000"]


def test_a_raised_mark_behind_words_stays_where_it_is():
    lines = _lines(
        _row("Name", "Office", "", "Shares"),
        _row("A. Person", "Director", "<sup>(1)</sup>", "7,500"),
        _row("B. Person", "Director", "", "9,000"),
    )
    assert lines[1] == ["A. Person", "Director", "(1)", "7,500"]


def test_a_mark_in_place_of_a_missing_price_stays_in_the_price_column():
    # The note explains why there is no price; it says nothing about the number of shares.
    lines = _lines(
        _row("Period", "Shares", "", (2, "Price"), "Under a plan", ""),
        _row("May", "59,200", "", "$", "143.50", "59,200", ""),
        _row("June, agreed", "22,000", "", (2, "<sup>(2)</sup>"), "22,000", ""),
        _row("July, agreed", "4,900", "<sup>(2)</sup>", (2, "<sup>(2)</sup>"), "4,900",
             "<sup>(2)</sup>"),
    )
    assert lines == [
        ["Period", "Shares", "Price", "Under a plan"],
        ["May", "59,200", "$ 143.50", "59,200"],
        ["June, agreed", "22,000", "(2)", "22,000"],
        ["July, agreed", "4,900 (2)", "(2)", "4,900 (2)"],
    ]


def test_a_raised_mark_beside_a_heading_stays_where_it_is():
    lines = _lines(
        _row("", "Shops", "<sup>(1)</sup>", "Cloud"),
        _row("Result", "41,000", "", "2,900"),
        _row("Other", "38,000", "", "1,350"),
    )
    assert ["", "Shops", "(1)", "Cloud"] in lines
    assert ["Result", "41,000", "", "2,900"] in lines


@pytest.mark.parametrize("style", [
    "vertical-align:top",
    "font-size:85%;vertical-align:top",
    "vertical-align:top;display:inline",
    "font-size:100%;vertical-align:top;display:inline",
    "position:relative;top:-0pt",
    "position:relative;margin-top:-3pt",
])
def test_text_aligned_to_its_top_or_moved_nowhere_is_not_raised(style):
    lines = _lines(
        _row("", "Shops", "Cloud"),
        _row("Result", "41,000", f'<div style="{style}">(1)</div>'),
        _row("Other", "38,000", f'<div style="{style}">(3)</div>'),
    )
    assert lines[1] == ["Result", "41,000", "(1)"]


def test_a_mark_is_written_once_behind_a_figure_that_spans_two_rows():
    table = (
        "<table>" + _row("", "Shops", "", "Cloud")
        + '<tr><td>Result</td><td rowspan="2">41,000</td><td><sup>(1)</sup></td><td>2,900</td></tr>'
        + "<tr><td>Other</td><td></td><td>1,350</td></tr></table>"
    )
    markdown = TableParser(BeautifulSoup(table, "lxml").find("table")).md()
    assert "| Result | 41,000 (1) | 2,900 |" in markdown
    assert markdown.count("(1)") == 1


def _failures(source, output):
    soup = BeautifulSoup(source, "lxml")
    return check_tables(soup, {id(soup.find("table")): output}, {}, {})


@pytest.mark.parametrize("raised", RAISED)
def test_the_completeness_check_reads_a_joined_mark_as_a_mark(raised):
    source = (
        "<table>" + _row("Period", "Shares", "", "Change")
        + _row("May", "59,200", raised.format(2), "(2)") + _row("June", "22,000", "", "(7)")
        + "</table>"
    )
    head = "| Period | Shares | Change |\n| --- | --- | --- |\n"
    june = "| June | 22,000 | (7) |"
    joined = _failures(source, head + "| May | 59,200 (2) | (2) |\n" + june)
    assert (joined.failures, joined.reported) == ((), ())
    # The mark never covers for a lost figure of the same number, and a lost mark is told.
    assert _failures(source, head + "| May | 59,200 (2) |  |\n" + june).failures
    lost = _failures(source, head + "| May | 59,200 | (2) |\n" + june)
    assert lost.failures or lost.reported


def test_the_completeness_check_still_finds_a_mark_in_a_cell_of_its_own():
    source = "<table>" + _row("Name", "Office", "", "Shares") + _row(
        "A. Person", "Director", RAISED[1].format(1), "7,500"
    ) + "</table>"
    output = "| Name | Office |  | Shares |\n| --- | --- | --- | --- |\n"
    report = _failures(source, output + "| A. Person | Director | (1) | 7,500 |")
    assert (report.failures, report.reported) == ((), ())


def test_a_mark_beside_a_year_heading_is_not_lost():
    lines = _lines(
        _row("", "2024", RAISED[0].format(1), "2023"),
        _row("Sales", "1,000", "", "900"),
        _row("Costs", "700", "", "600"),
    )
    assert ["", "2024", "(1)", "2023"] in lines


def test_a_mark_in_place_of_the_next_figure_stays_in_its_column():
    # The mark stands where Cloud has figures in other rows, or one column behind them.
    lines = _lines(
        _row("", "Shops", "Cloud", "", "Media"),
        _row("Result", "41,000", "", RAISED[0].format(1), "5"),
        _row("Other", "38,000", "2,900", "", "6"),
    )
    assert not any("41,000 (1)" in line for line in lines)


def test_a_mark_does_not_skip_a_figure_that_spans_from_the_row_above():
    table = (
        "<table>" + _row("", "Shops", "Cloud", "", "Media")
        + '<tr><td>Result</td><td>41,000</td><td rowspan="2">2,900</td><td></td><td>5</td></tr>'
        + "<tr><td>Other</td><td>38,000</td><td><sup>(1)</sup></td><td>6</td></tr></table>"
    )
    assert "38,000 (1)" not in TableParser(BeautifulSoup(table, "lxml").find("table")).md()


def test_a_column_of_marks_under_a_heading_of_its_own_stays():
    lines = _lines(
        _row("Period", "Shares", "Price"),
        _row("May", "22,000", RAISED[0].format(2)),
        _row("June", "31,000", RAISED[0].format(2)),
    )
    assert lines[1:] == [["May", "22,000", "(2)"], ["June", "31,000", "(2)"]]


def test_a_joined_mark_keeps_its_link_and_its_strikethrough():
    lines = _lines(
        _row("", "Shops", "", "Cloud"),
        _row("Result", "(7,663)", '<sup><a href="#fn3">(3)</a></sup>', "41"),
        _row("Other", "(38)", "<s><sup>(4)</sup></s>", "42"),
    )
    assert [line[1] for line in lines[1:]] == ["(7,663) [(3)](#fn3)", "(38) ~~(4)~~"]


def test_the_header_check_reads_the_source_text_of_a_joined_mark():
    table = BeautifulSoup(
        "<table>" + _row("", "Shops", "", "Cloud")
        + _row("Result", "(7,663)", RAISED[1].format(3), "41") + "</table>", "lxml"
    ).find("table")
    parser = TableParser(table)
    assert "(7,663) (3)" in parser.md()
    assert "(3)" in [cell.text for row in parser.cells for cell in row]


# --- Without proof the table stays as it is written without the join ----------------------

REVIEWED = json.loads((Path(__file__).parent / "fixtures" / "note_mark_tables.json").read_text("utf-8"))


@pytest.mark.parametrize("name", sorted(REVIEWED))
def test_a_reviewed_table_is_written_as_expected(name):
    """Made-up tables of two reviews: most must not change, the others show the join."""

    soup = BeautifulSoup(REVIEWED[name]["html"], "lxml")
    table = soup.find("table")
    markdown = TableParser(table).md()
    assert markdown.splitlines() == REVIEWED[name]["markdown"]
    report = check_tables(soup, {id(table): markdown}, {}, {})
    assert (report.failures, len(report.reported)) == ((), REVIEWED[name].get("reported", 0))


@pytest.mark.parametrize("raised", [
    '<span style="position:static;top:-3pt">(1)</span>',
    '<span style="top:-3pt">(1)</span>',
    '<span style="position:relative;top:-3pt;position:static">(1)</span>',
    '<span style="position:relative;top:-3pt;top:0">(1)</span>',
    '<span style="vertical-align:super;vertical-align:baseline">(1)</span>',
    '<sup style="vertical-align:baseline">(1)</sup>',
    '<div style="vertical-align:super">(1)</div>',
    '<div style="font-size:85%;vertical-align:top;display:inline"><ix:nonfraction>(1)</ix:nonfraction></div>',
    '<ix:nonfraction sign="-"><sup>(1)</sup></ix:nonfraction>',
    '<span style="position:static!important;position:relative;top:-3pt">(1)</span>',
    '<span style="position:relative;top:0 ! important;top:-3pt">(1)</span>',
    '<span style="position:relative;top:-0.0pt">(1)</span>',
    '<span style="position:relative;top:-20%">(1)</span>',
    '<span style="position:relative;top:3pt"><span style="position:relative;top:-3pt">(1)</span></span>',
    '<sup style="vertical-align:0pt">(1)</sup>',
    '<sup style="vertical-align:0.0em">(1)</sup>',
    '<sup style="vertical-align:-2pt">(1)</sup>',
    '<sup style="vertical-align:initial">(1)</sup>',
    '<sup style="position:relative;top:4pt">(1)</sup>',
    '<sup style="position:relative;bottom:-4pt">(1)</sup>',
    '<sup style="float:left">(1)</sup>',
])
def test_type_that_is_not_really_raised_or_an_amount_as_data_stays_a_figure(raised):
    lines = _lines(
        _row("", "Shops", "", "Cloud"),
        _row("Result", "41,000", raised, "2,900"),
        _row("Other", "38,000", "", "1,350"),
    )
    assert lines[1] == ["Result", "41,000", "(1)", "2,900"]


def test_the_marks_of_a_column_all_join_or_none_does():
    # "*" is no figure, so the first mark cannot join. Two ways in one column read worse.
    lines = _lines(
        _row("Name", "Granted", "", "Price"),
        _row("A. Person", "*", "<sup>(1)</sup>", "7"),
        _row("B. Person", "25,000", "<sup>(1)</sup>", "8"),
    )
    assert [line[2] for line in lines[1:]] == ["(1)", "(1)"]


def test_the_end_of_a_figure_joins_it_with_the_marks_of_its_column():
    # The column of the marks holds the "%" and ")%" of other rows, as in Alibaba's results.
    lines = _lines(
        _row("", (2, "2020"), (2, "2021")),
        _row("Result", "7,131", "", "(7,663)", "<sup>(3)</sup>"),
        _row("Margin", "6", "%", "(4", ")%"),
        _row("Share", "22", "%", "16", "%"),
    )
    assert lines == [
        ["", "2020", "2021"],
        ["Result", "7,131", "(7,663) (3)"],
        ["Margin", "6 %", "(4)%"],
        ["Share", "22 %", "16 %"],
    ]


@pytest.mark.parametrize(("mark", "line"), [
    ("<sup>(<span>1</span>)</sup>", "| Books | 42 (1) |"),
    ("<sup>(</sup><sup>1</sup><sup>)</sup>", "| Books | 42 | ( 1 ) |"),
])
def test_the_completeness_check_reads_a_mark_in_several_pieces(mark, line):
    source = "<table>" + _row("Item", "Sales", "") + _row("Books", "42", mark) + "</table>"
    output = "| Item | Sales |\n| --- | --- |\n"
    written = TableParser(BeautifulSoup(source, "lxml").find("table")).md()
    assert written.splitlines()[-1] == line
    report = _failures(source, written)
    assert (report.failures, report.reported) == ((), ())
    lost = _failures(source, output + "| Books | 42 |")
    assert lost.failures or lost.reported


@pytest.mark.parametrize("raised", RAISED)
@pytest.mark.parametrize("alike", [(0, 1, 2, 3), (1, 2, 3), (2, 3), (1, 2)])
def test_a_number_set_like_the_figures_of_its_row_is_no_mark(raised, alike):
    # "{}" in RAISED stands inside brackets, so the same type is put around each text.
    def set_like_the_mark(text):
        return raised.replace("({})", text)

    texts = ["Cash", "100", "(1)", "99"]
    source = "<table>" + _row("Item", (2, "Movement"), "Total") + _row(
        *(set_like_the_mark(text) if at in alike else text for at, text in enumerate(texts))
    ) + "</table>"
    parser = TableParser(BeautifulSoup(source, "lxml").find("table"))
    assert "| 100 | (1) | 99 |" in parser.md()
    # A lost "(1)" of such a row is reported as it was before marks joined: as a lost figure,
    # unless a tag or a style names it a superscript.
    lost = _failures(source, "| Item | Movement | Total |\n| --- | --- | --- |\n| Cash | 100 | 99 |")
    assert lost.reported if "sup" in raised else lost.failures


def test_a_mark_joins_beside_other_marks_of_its_row():
    lines = _lines(
        _row("", (2, "2020"), (2, "2021")),
        _row("Result", "7,131", "<sup>(2)</sup>", "(7,663)", "<sup>(3)</sup>"),
    )
    assert lines[1] == ["Result", "7,131 (2)", "(7,663) (3)"]


@pytest.mark.parametrize("width", [2, 3])
def test_a_mark_under_a_heading_its_figure_lacks_stays(width):
    # The cell of the mark starts beside "Price" and reaches under it: it stands for the price.
    lines = _lines(
        _row("Period", "Shares", "", (2, "Price")),
        _row("May", "31,521", (width, "<sup>(2)</sup>"), *[""] * (3 - width)),
        _row("June", "21,085", "", "$", "128.15"),
    )
    assert lines == [
        ["Period", "Shares", "", "Price"],
        ["May", "31,521", "(2)", ""],
        ["June", "21,085", "", "$ 128.15"],
    ]


def test_a_mark_does_not_pass_a_figure_that_reaches_down_from_the_row_above():
    lines = _lines(
        _row("Item", (2, "Amount"), ""),
        '<tr><td>A</td><td></td><td rowspan="2">200</td><td></td></tr>',
        _row("B", "100", "<sup>(1)</sup>"),
    )
    assert lines[1:] == [["A", "200", ""], ["B", "100", "(1)"]]


@pytest.mark.parametrize("mark", [
    '<s><sup>(2)</sup></s>', '<sup><a href="#n">(2)</a></sup>',
    '<s><sup><a href="#n">(2)</a></sup></s>',
])
def test_a_mark_behind_a_percent_sign_keeps_its_link_and_its_strikethrough(mark):
    rows = [_row("Item", "Sales", ""), _row("Books", "120", "<sup>(1)</sup>"),
            _row("Margin", "76", "%" + mark)]
    parser = TableParser(BeautifulSoup(f"<table>{''.join(rows)}</table>", "lxml").find("table"))
    text = parser.md()
    assert ("~~" in text) == ("<s>" in mark)
    assert ("](#n)" in text) == ("href" in mark)


def test_a_mark_that_reaches_into_the_next_column_of_the_body_stays():
    # The names of the columns stand in a row of the body here, so no heading tells them apart.
    lines = _lines(
        _row("", (5, "As of June 30,")),
        _row("Item", "Shares", "", "", "Price", ""),
        _row("May", "31,521", (3, "<sup>(2)</sup>"), ""),
        _row("June", "21,085", "", "", "128.15", ""),
    )
    row = {line[0]: line for line in lines}
    assert "31,521" in row["May"] and "(2)" in row["May"]


def test_a_percent_sign_with_a_mark_in_its_own_cell_stays():
    # The completeness check reads such a mark as a figure once it stands behind another one.
    moved = '<span style="position:relative;top:-3pt">(2)</span>'
    source = "<table>" + _row("Item", "Sales", "") + _row(
        "Books", "120", "<sup>(1)</sup>"
    ) + _row("Margin", "76", "%" + moved) + "</table>"
    soup = BeautifulSoup(source, "lxml")
    table = soup.find("table")
    markdown = TableParser(table).md()
    assert "| 76 | % (2) |" in markdown
    assert not check_tables(soup, {id(table): markdown}, {}, {}).failures


@pytest.mark.parametrize(("size", "loss"), [
    ("", '<span style="position:relative;top:-0.5pt">(1)</span>'),
    ("", '<span style="position:relative;top:-3pt">(1)</span>'),
    ("", '<span style="position:relative;bottom:1pt">(1)</span>'),
    ("", '<span style="vertical-align:super">(1)</span>'),
    ("", '<span style="font-size:10pt;position:relative;top:-1pt">(1)</span>'),
    ("font-size:10pt", '<span style="font-size:10pt;position:relative;top:-1pt">(1)</span>'),
    ("font-size:10pt", '<span style="font-size:9.5pt;position:relative;top:-1pt">(1)</span>'),
    ("font-size:10pt", '<sup style="font-size:10pt">(1)</sup>'),
    ("font-size:8pt", '<span style="position:relative;top:-1pt">(1)</span>'),
    ("font-size:7pt", '<span style="font-size:6.5pt;position:relative;top:-1pt">(1)</span>'),
    ("font:7pt Arial", '<span style="font-size:6.5pt;position:relative;top:-1pt">(1)</span>'),
    ("font-size:small", '<span style="font-size:6.5pt;position:relative;top:-1pt">(1)</span>'),
    ("font-size:85%", '<span style="font-size:85%;position:relative;top:-0.5pt">(1)</span>'),
    ("font-size:10pt", '<sup style="font:10pt Arial">(1)</sup>'),
    ("font-size:10pt", '<sup><span style="font:10pt Arial">(1)</span></sup>'),
    ("font-size:10pt", '<sup><font size="2">(1)</font></sup>'),
])
def test_a_loss_moved_up_in_the_size_of_its_row_stays_a_number(size, loss):
    lines = _lines(
        _row("Item", (2, "Changes"), "Net"),
        _row("Cash", f'<span style="{size}">100</span>', loss, f'<span style="{size}">99</span>'),
    )
    assert lines[1] == ["Cash", "100", "(1)", "99"]


@pytest.mark.parametrize("page", ["<style>td {{font-size:9pt}}</style>{}", '<div class="small">{}</div>'])
def test_a_size_that_a_stylesheet_may_set_proves_no_smaller_type(page):
    loss = '<span style="font-size:9pt;position:relative;top:-1pt">(1)</span>'
    source = "<table>" + _row("Item", (2, "Changes"), "Net") + _row("Cash", "100", loss, "99") + "</table>"
    markdown = TableParser(BeautifulSoup(page.format(source), "lxml").find("table")).md()
    assert "| Cash | 100 | (1) | 99 |" in markdown


@pytest.mark.parametrize("mark", [
    '<span style="font-size:6.5pt;position:relative;top:-3.5pt">(1)</span>',
    '<sup style="font-size:7.5pt;vertical-align:top">(1)</sup>',
    '<sup style="font-size:85%;vertical-align:top">(1)</sup>',
    "<sup>(1)</sup>",
])
def test_a_mark_in_smaller_type_than_its_row_still_joins(mark):
    size = '<span style="font-size:10pt">{}</span>'
    lines = _lines(
        _row("Item", (2, "Changes"), "Net"),
        _row(size.format("Cash"), size.format("100"), mark, size.format("99")),
    )
    assert lines[1] == ["Cash", "100 (1)", "99"]


@pytest.mark.parametrize("rows", ["2", "0"])  # "0" reaches down to the end of the table
@pytest.mark.parametrize("place", ["top", "middle", "bottom"])
def test_a_mark_beside_two_rows_joins_neither(place, rows):
    source = (
        "<table>" + _row("Item", "Sales", "") + "<tr><td>East</td><td>100</td>"
        f'<td rowspan="{rows}" style="vertical-align:{place}"><sup>(1)</sup></td></tr>'
        + "<tr><td>West</td><td>200</td></tr></table>"
    )
    markdown = TableParser(BeautifulSoup(source, "lxml").find("table")).md()
    assert "| East | 100 | (1) |" in markdown


@pytest.mark.parametrize("headings", [("Gains", "Losses"), ("Shares", "Price")])
@pytest.mark.parametrize("raised", [
    '<span style="position:relative;top:-1pt">(1)</span>',
    '<span style="font-size:6.5pt;position:relative;top:-3.5pt">(1)</span>',
])
def test_a_lost_number_under_its_own_heading_is_a_failure(headings, raised):
    # The mark does not join here, so the check reads the cell as it did before marks joined.
    source = "<table>" + _row("Item", *headings, "Total") + _row("Cash", "100", raised, "99") + "</table>"
    head = "| Item | {} | {} | Total |\n| --- | --- | --- | --- |\n".format(*headings)
    kept = _failures(source, head + "| Cash | 100 | (1) | 99 |")
    assert (kept.failures, kept.reported) == ((), ())
    lost = _failures(source, head + "| Cash | 100 |  | 99 |")
    assert lost.failures == ("table 1: missing -1 x1 [body] (total 1)",)
    assert lost.reported == ()


@pytest.mark.parametrize("raised", ["<sup>{}</sup>", '<span style="font-size:6.5pt;position:relative;top:-3.5pt">{}</span>'])
@pytest.mark.parametrize("tag", ["ix:nonfraction", "nonfraction", "ix:fraction", "fraction"])
def test_a_number_tagged_as_data_is_no_mark_with_or_without_a_prefix(raised, tag):
    lines = _lines(
        _row("Item", (2, "Changes"), "Net"),
        _row("Cash", "100", raised.format(f'(<{tag} sign="-">1</{tag}>)'), "99"),
    )
    assert "".join(lines[1][2].split()) == "(1)" and lines[1][1] == "100"
