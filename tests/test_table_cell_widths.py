"""Columns are merged by where cells stand over each other, not only by where they start.

A filing often starts a heading and its figure in different source columns, and a browser
shows them over each other because one of the two cells is wide enough to reach the other.
All tables here are made up.
"""

import json
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from sec2md.table_parser import TableParser


def _row(*cells):
    """One source row from (width, text) pairs; a bare number is that many empty columns."""

    html = []
    for cell in cells:
        if isinstance(cell, int):
            html.append("<td></td>" * cell)
        else:
            html.append(f'<td colspan="{cell[0]}">{cell[1]}</td>')
    return f"<tr>{''.join(html)}</tr>"


def _lines(*rows):
    table = BeautifulSoup(f"<table>{''.join(rows)}</table>", "lxml").find("table")
    return [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in TableParser(table).md().splitlines()
        if "---" not in line
    ]


# --- A heading that starts where only the end of its figure stands ------------------------


def test_a_heading_joins_the_wide_figure_that_reaches_it():
    lines = _lines(
        _row((2, "Year ended June 30,"), 4, (1, "2025"), 5, (1, "2024"), 5, (1, "2023")),
        _row((2, "Fee per unit"), 1, (1, "$"), (3, "0.75 – 0.83"), 2, (1, "$"),
             (3, "0.68 – 0.75"), 2, (1, "$"), (3, "0.62 – 0.68")),
        _row((2, "Rates"), 2, (3, "3.4% – 5.5%"), 3, (3, "3.8% – 5.6%"), 3, (3, "2.0% – 5.4%")),
    )
    assert lines == [
        ["Year ended June 30,", "2025", "2024", "2023"],
        ["Fee per unit", "$ 0.75 – 0.83", "$ 0.68 – 0.75", "$ 0.62 – 0.68"],
        ["Rates", "3.4% – 5.5%", "3.8% – 5.6%", "2.0% – 5.4%"],
    ]


def test_a_period_label_that_starts_after_its_figure_still_heads_it():
    lines = _lines(
        _row((1, "(In millions)"), 1, (6, "Three Months Ended December 31,"), 5,
             (5, "Six Months Ended December 31,")),
        _row(2, (2, "2022"), 2, (2, "2021"), 2, (4, "2022"), 2, (2, "2021")),
        _row((1, "Tools"), 1, (1, "$"), (1, "19,500"), 2, (1, "$"), (1, "16,300"), 2, (1, "$"),
             (3, "37,900"), 2, (1, "$"), (1, "31,400")),
        _row((1, "Services"), 2, (1, "7,500"), 3, (1, "7,200"), 3, (3, "14,900"), 3,
             (1, "14,100")),
    )
    assert lines == [
        ["(In millions)", "Three Months Ended December 31, — 2022",
         "Three Months Ended December 31, — 2021", "Six Months Ended December 31, — 2022",
         "Six Months Ended December 31, — 2021"],
        ["Tools", "$ 19,500", "$ 16,300", "$ 37,900", "$ 31,400"],
        ["Services", "7,500", "7,200", "14,900", "14,100"],
    ]


def test_figures_that_start_in_different_columns_stay_apart():
    # Two rows start their amounts one column earlier than the others, over the end of 2022.
    # That is how a rate or a face amount in a column of its own looks too, so it is no proof.
    lines = _lines(
        _row(1, (7, "Six Months Ended June 30")),
        _row(1, (2, "2023"), 2, (3, "2022")),
        _row((1, "Wages"), (1, "$"), (1, "3,180"), 2, (1, "$"), (2, "3,010")),
        _row((1, "Pensions"), 1, (1, "1,340"), 4, (1, "1,350")),
        _row((1, "Factories"), (1, "$"), (1, "6,460"), (1, "$"), (4, "6,350")),
    )
    assert lines == [
        ["", "Six Months Ended June 30 — 2023", "Six Months Ended June 30",
         "Six Months Ended June 30 — 2022"],
        ["Wages", "$ 3,180", "", "$ 3,010"],
        ["Pensions", "1,340", "", "1,350"],
        ["Factories", "$ 6,460", "$ 6,350", ""],
    ]


def test_a_figure_does_not_take_the_heading_of_the_next_figure():
    # 1,000 is wide enough to reach under 2021, but 2021 heads 900.
    lines = _lines(
        _row(1, (2, "2022"), (2, "2021")),
        _row((1, "Sales"), 1, (2, "1,000"), (1, "900")),
        _row((1, "Costs"), 1, (2, "700"), (1, "600")),
    )
    assert [line[-1] for line in lines] == ["2021", "900", "600"]
    assert lines[0][1] == "2022"
    assert lines[1][1] == "1,000"


def test_an_unheaded_figure_does_not_take_the_heading_of_the_next_figure():
    # The first figure has no heading of its own; 2021 reaches on over 900.
    lines = _lines(
        _row(3, (2, "2021")),
        _row((1, "Sales"), 1, (2, "1,000"), (1, "900")),
        _row((1, "Costs"), 1, (2, "700"), (1, "600")),
    )
    heads = dict(zip(lines[1], lines[0]))
    assert heads["900"] == "2021"
    assert heads["1,000"] == ""


def test_a_wide_row_label_does_not_take_a_heading_without_figures():
    lines = _lines(
        _row(2, (1, "Note"), 1, (1, "2025")),
        _row((3, "Sales"), 1, (1, "1,000")),
        _row((3, "Costs"), 1, (1, "700")),
    )
    assert lines == [
        ["", "Note", "2025"],
        ["Sales", "", "1,000"],
        ["Costs", "", "700"],
    ]


# --- A cell that belongs to the columns it reaches, not to its left neighbour ------------


def test_a_label_that_starts_before_its_figure_stays_over_it():
    # The labels start one column before their figures, in a row that is not a header row.
    lines = _lines(
        _row(1, (8, "Year ended March 31,")),
        _row(1, (2, "2020"), 1, (5, "2021")),
        _row(1, (2, "RMB"), 1, (2, "RMB"), 1, (2, "US$<sup>(1)</sup>"), (2, "YoY % Change")),
        _row(1, (9, "(in millions, except percentages)")),
        _row((1, "Sales"), 1, (1, "1,500"), 2, (1, "2,000"), 2, (1, "310"), 1, (1, "33"),
             (1, "%")),
    )
    assert lines == [
        ["", "Year ended March 31, — 2020", "Year ended March 31, — 2021",
         "Year ended March 31, — 2021", ""],
        ["", "RMB", "RMB", "US$ (1)", "YoY % Change"],
        ["", "(in millions, except percentages)", "", "", ""],
        ["Sales", "1,500", "2,000", "310", "33 %"],
    ]


def test_a_label_is_not_joined_to_the_brackets_on_its_left():
    lines = _lines(
        _row(1, (8, "Year ended March 31,")),
        _row(1, (2, "2020"), 1, (5, "2021")),
        _row(1, (2, "RMB"), 1, (2, "RMB"), 1, (2, "US$<sup>(1)</sup>")),
        _row(1, (8, "(in millions, except percentages)")),
        _row((1, "Sales"), 1, (1, "1,500"), 2, (1, "2,000"), 2, (1, "310"), 1),
        _row((1, "Result"), 1, (1, "710"), 2, (1, "(76)"), (1, "<sup>(3)</sup>"), 1, (1, "(11"), (1, ")")),
        _row((1, "Margin"), 1, (1, "6"), (1, "%"), 1, (1, "(4"), (1, ")%"), 3),
    )
    row = {line[0]: line for line in lines[2:]}
    labels = lines[1]
    assert labels[row["Sales"].index("310")] == "US$ (1)"
    assert labels[row["Result"].index("(11)")] == "US$ (1)"


def test_an_amount_is_not_joined_to_the_bracket_column_on_its_left():
    # The ")" of "(Note 1" has a column of its own, and the amounts start in two columns.
    lines = _lines(
        _row(1, (8, "Market Value")),
        _row(1, (4, "Unit Price"), 1, (3, "")),
        _row((1, "Holdings"), (4, "(US$)"), (3, "Total Amount"), (1, "Pledged")),
        _row((1, "Fund A"), (2, "$"), (1, "-"), 1, (1, "$"), (2, "772,400"), (1, "Nil")),
        _row((1, "Fund B"), 1, (2, "1,360(Note 1"), (1, ")"), 2, (1, "63,400"), (1, "Nil")),
        _row((1, "Fund C"), 1, (2, "-"), 3, (1, "51,200"), (1, "Nil")),
    )
    row = {line[0]: line for line in lines[1:]}
    column = row["Fund A"].index("$ 772,400")
    assert row["Fund B"][column] == "63,400"
    assert row["Fund C"][column] == "51,200"
    assert row["Holdings"][column] == "Total Amount"
    assert "Unit Price" not in lines[0][column]


def test_a_wide_percent_sign_stays_with_its_figure():
    lines = _lines(
        _row(1, (3, "Share"), (2, "Amount")),
        _row((1, "North"), (1, "25"), (3, "%"), (1, "1,000")),
        _row((1, "South"), (1, "75"), (2, "%"), (1, "$"), (1, "3,000")),
    )
    row = {line[0]: line for line in lines}
    assert row["North"][1] == "25 %"
    assert row["South"][1] == "75 %"


def test_a_currency_sign_stays_with_a_wide_dash():
    # The dash reaches over the column the other amounts start in; it is still "$ -".
    lines = _lines(
        _row((1, "Lender"), (4, "Balance"), (1, "Purpose")),
        _row((1, "North"), (1, "$"), (2, "-"), 1, (1, "Working capital")),
        _row((1, "South"), 2, (1, "41,600"), 1, (1, "Working capital")),
        _row((1, "South"), (2, "(US$"), (1, "6,000"), (1, ")"), (1, "Working capital")),
    )
    assert "$ -" in lines[1]


def test_words_among_the_figures_do_not_split_a_column():
    # "Note 3" stands in place of an amount and reaches as far as the amounts do.
    lines = _lines(
        _row((1, "Holdings"), (5, "Income"), (1, "Remark")),
        _row((1, "Fund A"), (2, "$"), (2, "(996"), (1, ")"), (1, "Subsidiary")),
        _row((1, "Fund B"), 1, (3, "Note 3"), 1, (1, "Associate")),
        _row((1, "Fund C"), 3, (1, "(171"), (1, ")"), (1, "Associate")),
        _row((1, "Fund D"), (3, "(US$"), (1, "6,053"), (1, ")"), (1, "Associate")),
    )
    assert "$ (996" in lines[1]


def test_an_indented_row_label_stays_in_the_label_column():
    lines = _lines(
        _row(4, (1, "2025")),
        _row((4, "Sales"), (1, "1,000")),
        _row(1, (3, "of which abroad"), (1, "400")),
    )
    assert lines == [["", "2025"], ["Sales", "1,000"], ["of which abroad", "400"]]


def test_a_caption_over_all_figures_does_not_hand_on_a_heading():
    # "(in millions)" stands over every figure, so it does not tie the first one to 2021.
    lines = _lines(
        _row(3, (2, "2021")),
        _row(1, (4, "(in millions)")),
        _row((1, "Sales"), 1, (2, "1,000"), (1, "900")),
        _row((1, "Costs"), 1, (2, "700"), (1, "600")),
    )
    heads = dict(zip(lines[1], lines[0]))
    assert "2021" in heads["900"]
    assert "2021" not in heads["1,000"]


def test_a_wide_text_does_not_take_the_heading_of_the_figures_beside_it():
    # The heading starts one column before its figures, over the end of a wide text.
    lines = _lines(
        _row(3, (1, "2025"), 1, (1, "2024")),
        _row((1, "1"), (3, "Series 2 notes"), (1, "1,000"), (1, "900")),
        _row((1, "2"), (3, "Series 3 notes"), (1, "2,000"), (1, "1,900")),
    )
    heads = dict(zip(lines[1], lines[0]))
    assert (heads["1,000"], heads["900"]) == ("2025", "2024")
    assert heads["Series 2 notes"] == ""


def test_a_heading_over_a_wide_range_of_years_joins_it():
    lines = _lines(
        _row(1, (1, "Amount"), 1, (1, "Average life"), 1),
        _row((1, "Patents"), (1, "1,500"), (2, "9 years"), 1),
        _row((1, "Brands"), (1, "700"), (2, "4 years"), 1),
    )
    assert lines[:2] == [["", "Amount", "Average life"], ["Patents", "1,500", "9 years"]]


# --- Without proof the table stays as the older rules write it ---------------------------


def test_a_note_number_does_not_take_the_heading_of_the_amount_beside_it():
    lines = _lines(
        _row(2, (1, "2025"), 1, (1, "2024")),
        _row(1, (1, "Note")),
        _row((1, "Debt"), (2, "1"), (1, "100"), (1, "90")),
    )
    assert lines == [["", "Note", "2025", "2024"], ["Debt", "1", "100", "90"]]


def test_a_note_number_without_a_heading_does_not_take_the_heading_of_the_amounts():
    # With and without a heading over all amounts, and with an amount missing beside a number.
    years = _row(2, (1, "2025"), 1, (1, "2024"))
    debt = _row((1, "Debt"), (2, "1"), (1, "100"), (1, "90"))
    loans = _row((1, "Loans"), (2, "12"), 1, (1, "80"))
    assert _lines(years, debt, loans) == [
        ["", "", "2025", "2024"], ["Debt", "1", "100", "90"], ["Loans", "12", "", "80"],
    ]
    lines = _lines(_row(1, (4, "As of June 30,")), years, debt, loans)
    heads = dict(zip(lines[1], lines[0]))
    assert (heads["1"], heads["100"]) == ("As of June 30,", "As of June 30, — 2025")


def test_a_number_does_not_take_a_heading_that_has_no_amounts_yet():
    lines = _lines(
        _row(2, (1, "2025"), 1, (1, "2024")),
        _row((1, "Debt"), (2, "1"), 1, (1, "90")),
        _row((1, "Loans"), (2, "2"), 1, (1, "80")),
    )
    assert dict(zip(lines[1], lines[0]))["1"] == ""


@pytest.mark.parametrize("text", ["N/A", "n.m.", "Nil", "None", "—", "(a)", "Note 3", "Secured"])
def test_words_in_a_row_of_the_body_do_not_split_the_column_of_a_year(text):
    lines = _lines(
        _row((1, "Account"), (1, "2025"), 2, (1, "2024"), (1, "2023")),
        _row((1, "Cash"), 1, (2, text)),
        _row((1, "Bonds"), (1, "140"), 1, (1, "(a)"), (1, "110"), (1, "80")),
        _row((1, "Loans"), 1, (1, "520"), 1, (1, "500"), (1, "400")),
    )
    assert lines == [
        ["Account", "2025", "", "2024", "2023"],
        ["Cash", text, "", "", ""],
        ["Bonds", "140", "(a)", "110", "80"],
        ["Loans", "520", "", "500", "400"],
    ]


def test_words_over_every_figure_do_not_take_a_figure_away_from_its_year():
    lines = _lines(
        _row((1, "Account"), (1, "2025"), 2, (1, "2024"), (1, "2023")),
        _row((1, "Kind"), (1, "Public"), (2, "Secured"), (1, "Public"), (1, "Public")),
        _row((1, "Bonds"), (1, "140"), 1, (1, "(a)"), (1, "110"), (1, "80")),
        _row((1, "Loans"), 1, (1, "520"), 1, (1, "500"), (1, "400")),
    )
    row = {line[0]: line for line in lines}
    assert row["Account"][row["Bonds"].index("140")] == "2025"
    assert row["Loans"].index("520") in (row["Bonds"].index("140"), row["Kind"].index("Secured"))


def test_a_row_of_figures_taken_for_a_heading_heads_nothing():
    # The older rules read the first row as a second heading row. Its lengths of time are no
    # headings, so they must not come to stand over the figures of another column as well.
    lines = _lines(
        _row((1, "(In millions)"), 2, (2, "East"), (2, "West")),
        _row((1, "Item A"), 1, (1, "7 years"), 1, (1, "9 years"), 1, (1, "4 years")),
        _row((1, "Item B"), (2, "142.5"), (2, "149.5"), (2, "156.5")),
        _row((1, "Item C"), 1, (1, "2 years"), 1, (1, "3 years"), 1, (1, "5 years")),
    )
    assert lines[0] == [
        "(In millions) — Item A", "", "7 years", "East", "East — 9 years", "West", "West — 4 years",
    ]


def test_a_length_of_time_beside_amounts_stays_where_it_is():
    # "9 years" and "8 years" reach under the years, but other amounts stand there already.
    lines = _lines(
        _row((1, "(In thousands)"), 1, (1, "2025"), 2, (1, "2024"), 1),
        _row((1, "Stores opened"), 1, (1, "120"), (1, "(1)"), 1, (1, "98"), 1),
        _row((1, "Average lease term"), (2, "9 years"), 1, (2, "8 years"), 1),
    )
    assert lines == [
        ["(In thousands)", "", "2025", "", "2024"],
        ["Stores opened", "", "120", "(1)", "98"],
        ["Average lease term", "9 years", "", "8 years", ""],
    ]


REVIEWED = json.loads(
    (Path(__file__).parent / "fixtures" / "width_merge_tables.json").read_text("utf-8")
)


@pytest.mark.parametrize("name", sorted(REVIEWED))
def test_a_reviewed_table_is_not_merged_by_width(name):
    """Made-up tables of a review: rates, lives, shares and the numbers of notes on a line of
    their own, a row that only looks like labels, and references that are no amounts."""

    table = BeautifulSoup(REVIEWED[name]["html"], "lxml").find("table")
    assert TableParser(table).md().splitlines() == REVIEWED[name]["markdown"]


@pytest.mark.parametrize("cells", [
    ["USD 1,000", "USD 900", "USD 800"], ["1,000 (a)", "900", "800"], ["N/A", "AAA", "BB"],
])
def test_a_row_of_the_body_keeps_its_year_beside_a_column_of_notes(cells):
    lines = _lines(
        _row((1, "Item"), (1, "2025"), 2, (1, "2024"), (1, "2023")),
        _row((1, "Par"), 1, (2, cells[0]), (1, cells[1]), (1, cells[2])),
        _row((1, "Issued"), (1, "14"), 1, (1, "<sup>(1)</sup>"), (1, "110"), (1, "180")),
    )
    assert dict(zip(lines[1], lines[0]))[cells[0]] == "2025"


@pytest.mark.parametrize("rate", ["4.25%", "10.1", "25 – 30 years", "USD 1,000"])
def test_a_figure_alone_on_its_line_does_not_take_a_year_without_amounts(rate):
    # 2025 has no amounts at all; the other rows fill 2024, the line of the rate does not.
    lines = _lines(
        _row(3, (1, "2025"), (1, "2024")),
        _row((1, "Due May 2031"), 3, (1, "1,250")),
        _row((1, "Notes"), (3, rate), 1),
    )
    assert dict(zip(lines[2], lines[0]))[rate] == ""


def test_a_heading_over_two_columns_does_not_take_the_rate_beside_its_amounts():
    # The first column under 2025 is empty; its amounts stand in the second.
    lines = _lines(
        _row(3, (2, "2025"), (1, "2024")),
        _row((1, "Notes"), (3, "4.25%"), (1, ""), (1, "900")),
        _row((1, "Due May 2031"), 3, (1, "1,250"), (1, "1,100")),
    )
    assert dict(zip(lines[1], lines[0]))["4.25%"] == ""


@pytest.mark.parametrize("rows", [
    # Only one line has figures, so nothing shows which column they fill.
    [_row((1, "Notes"), (3, "4.25%"), (1, "900"))],
    # No other column is filled.
    [_row((1, "Notes A"), (3, "4.25%"), 1), _row((1, "Notes B"), (3, "3.75%"), 1)],
    # The first figure stands in a wider cell than the second.
    [_row((1, "Notes A"), (3, "4.25%"), (1, "900")), _row((1, "Notes B"), 1, (2, "1,250"), (1, "800"))],
    # One line leaves 2024 open that the other fills.
    [_row((1, "Notes A"), (3, "4.25%"), 1), _row((1, "Notes B"), (3, "3.75%"), (1, "800"))],
])
def test_thin_evidence_does_not_give_a_figure_a_year(rows):
    plain = _lines(_row(3, (1, "2025"), (1, "2024")), *rows)
    head = dict(zip(plain[1], plain[0]))
    assert head["4.25%"] == ""


def test_a_figure_that_ends_before_the_heading_ends_does_not_take_it():
    lines = _lines(
        _row(3, (3, "2025"), (1, "2024")),
        _row((1, "Notes A"), (3, "4.25%"), 2, (1, "900")),
        _row((1, "Notes B"), (3, "3.75%"), 2, (1, "800")),
        _row((1, "Total"), 5, (1, "")),
    )
    assert dict(zip(lines[1], lines[0]))["4.25%"] == ""


@pytest.mark.parametrize("amount", [
    "USD 1,000 (a)", "USD 1,000 (a)(b)", "USD 1,000 *", "US$ 5 (a)", "approx. USD 1,000",
    "USD 1,000<sup>(a)</sup>", "(USD 1,000) (a)", "NTD 1,000 (a)", "Approximately 1,000", "NTD 2.5 (a)",
])
def test_an_amount_with_a_currency_and_a_note_keeps_its_year(amount):
    lines = _lines(
        _row((1, "Item"), (1, "2025"), 2, (1, "2024"), (1, "2023")),
        _row((1, "Par"), 1, (2, amount), (1, amount), (1, amount)),
        _row((1, "Issued"), (1, "—"), 1, (1, "<sup>(1)</sup>"), (1, "110"), (1, "180")),
    )
    assert lines[1][1] and dict(zip(lines[0], lines[1]))["2025"] == lines[1][1]


@pytest.mark.parametrize("reference", [
    '(<a href="#n">{}</a>)', '[<a href="#n">{}</a>]', '<a href="#n">{}</a> (a)', '<a href="#n">{}</a> (1)',
    "(<sup>{}</sup>)", '(<span style="vertical-align:super">{}</span>)',
])
@pytest.mark.parametrize("numbers", [("1.2", "1.3"), ("101", "102")])
def test_a_reference_with_its_brackets_outside_takes_no_year(reference, numbers):
    lines = _lines(
        _row((1, "Item"), 1, (1, "2025"), (1, "2024")),
        _row((1, "Debt"), (2, reference.format(numbers[0])), (1, "900")),
        _row((1, "Loans"), (2, reference.format(numbers[1])), (1, "800")),
    )
    assert [dict(zip(lines[0], line))["2025"] for line in lines[1:]] == ["", ""]


def test_a_range_of_references_with_one_link_takes_no_year():
    lines = _lines(
        _row((1, "Item"), 1, (1, "2025"), (1, "2024")),
        _row((1, "Debt"), (2, '<a href="#n1">101</a> – 102'), (1, "900")),
        _row((1, "Loans"), (2, '<a href="#n3">103</a> – 104'), (1, "800")),
    )
    assert [dict(zip(lines[0], line))["2025"] for line in lines[1:]] == ["", ""]


@pytest.mark.parametrize("old", ["<s>2025</s>", "<strike>2025</strike>", '<span style="text-decoration:line-through">2025</span>'])
def test_a_struck_heading_is_kept_beside_the_same_text(old):
    lines = _lines(
        _row((1, "Item"), 1, (1, "2025"), (1, "2024")),
        _row(1, (2, old), 1),
        _row((1, "Sales"), (2, "100"), (1, "50")),
        _row((1, "Costs"), (2, "200"), (1, "60")),
    )
    assert lines[0] == ["Item", "~~2025~~", "2025", "2024"]
