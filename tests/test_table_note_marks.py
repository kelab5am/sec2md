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


@pytest.mark.parametrize("mark", ["<sup>(<span>1</span>)</sup>", "<sup>(</sup><sup>1</sup><sup>)</sup>"])
def test_the_completeness_check_reads_a_mark_in_several_pieces(mark):
    source = "<table>" + _row("Item", "Sales", "") + _row("Books", "42", mark) + "</table>"
    output = "| Item | Sales |\n| --- | --- |\n"
    report = _failures(source, output + "| Books | 42 (1) |")
    assert (report.failures, report.reported) == ((), ())
    lost = _failures(source, output + "| Books | 42 |")
    assert lost.failures or lost.reported
