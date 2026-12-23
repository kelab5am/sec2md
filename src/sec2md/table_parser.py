from __future__ import annotations

import re
import logging
from collections import Counter
from bs4 import Tag
from bs4.element import (
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    PageElement,
    ProcessingInstruction,
)
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache
from itertools import takewhile
from typing import Callable, List, Literal, Optional, Sequence, cast
from urllib.parse import urljoin

from sec2md.positioned_layout import ABSOLUTE_RE, is_line_fragment, space_between
from sec2md.quality import _normalized_numbers, normalize_numeric_token
from sec2md import table_roles
from sec2md.table_roles import (
    CURRENCY_MARKERS,
    CURRENCY_PATTERN,
    STRIKE_MARKER,
    ZERO_WIDTH_CHARACTERS,
    OriginCell,
    is_complete_number,
    is_currency_marker,
    is_nil_value,
    is_period_text,
    is_year_like,
    row_roles,
    visible_text,
)

logger = logging.getLogger(__name__)

BULLETS = {"•", "●", "◦", "–", "-", "—", "·", ""}

StructuralColumn = Literal["currency", "open_paren", "close_paren", "percent"]
STRUCTURAL_MARKERS: dict[str, StructuralColumn] = {
    "$": "currency",
    "(": "open_paren",
    ")": "close_paren",
    "%": "percent",
}
# EXTENDED (R3.4, R4): ")%" closes a percentage negative and every marker of the closed
# currency list behaves as "$".
EXTENDED_MARKERS: dict[str, StructuralColumn] = {
    **STRUCTURAL_MARKERS,
    ")%": "close_paren",
    **{marker: "currency" for marker in CURRENCY_MARKERS},
}
# EXTENDED (spec 2026-10-24 D8): a close marker followed only by footnote references,
# ")%<sup>(3)</sup>" read as ")% (3)", is that marker; the references follow the merged token.
_FOOTNOTED_CLOSE_MARKER = re.compile(r"^(\)%?|%)\s*((?:(?:\(\d{1,2}\)|\[\w{1,2}\]|\*+)\s*)+)$")
_CLOSE_SIDE = frozenset({"close_paren", "percent"})
# Local numeric rules for EXTENDED validation (R3.3, R4); strict's normalizer is unchanged.
_CURRENCY_PREFIX = re.compile(rf"^(\(?\s*){CURRENCY_PATTERN}\s*")
_LEADING_DOT = re.compile(r"(?<!\d)\.(?=\d)")


class StructuralPolicy(Enum):
    """Vocabulary and thresholds of the structural helpers (spec R9).

    LEGACY keeps today's rules; xlsx_tables.prepare_table relies on them through a bare
    ``object.__new__(TableParser)``. EXTENDED adds the Markdown render's rules (R3, R4).
    """

    LEGACY = "legacy"
    EXTENDED = "extended"


LEGACY = StructuralPolicy.LEGACY
EXTENDED = StructuralPolicy.EXTENDED

_ZERO_WIDTH = str.maketrans(dict.fromkeys(ZERO_WIDTH_CHARACTERS))

_BLOCK_DESCENDANT_TAGS = {
    "address", "article", "blockquote", "br", "caption", "center", "dd", "div", "dl", "dt",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "ol", "p", "pre",
    "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}
# Footnote markers stay apart from the text they follow: "$5.2<sup>1</sup>" is not "$5.21".
_MARKER_TAGS = {"sup", "sub"}
# Text set apart by its style: blocks and inline-block boxes, absolutely positioned text,
# superscripts (vertical-align, or Workiva's raised "position:relative;top:-3.5pt"; a
# relative offset that does not raise the text only kerns it), and a gap made with
# horizontal padding or margin (Workiva's "Item 1.<span style="padding-left:22.5pt">").
_SEPARATE_STYLE = re.compile(
    r"display\s*:\s*(?:block|inline-block|flex|grid|table|list-item)"
    r"|(?<![\w-])position\s*:\s*absolute|vertical-align\s*:\s*(?:super|sub)"
    r"|(?<![\w-])top\s*:\s*-\s*\d*\.?\d*[1-9]"
    r"|(?:padding|margin)-(?:left|right)\s*:\s*\d*\.?\d*[1-9]",
    re.I,
)
# The smaller type of a note mark, in percent of the text around it (_is_raised).
_SMALLER_SIZE = re.compile(r"[1-9]?\d(?:\.\d+)?%")
# Small type: note marks are set in 75% or 85% of the type around them, or, where a filing
# gives both sizes, in three quarters of it at most ("5.25pt" beside "7pt").
_SMALL_PERCENT = 85
_SMALL_SHARE = 0.8
_TYPE_SIZE = re.compile(r"(\d+\.?\d*|\.\d+)(pt|px)")
_IMPORTANT = re.compile(r"\s*!\s*important\s*$")
_LENGTH = re.compile(r"([-+]?)(\d+\.?\d*|\.\d+)(?:p[xtc]|r?em|ex|ch|in|[cm]m)?")
_BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6"}
NOTE_MARK = re.compile(r"\(\d{1,2}\)")
# Struck-through text: a blacklined deletion ("84</font><font>86", 84 struck, 86 inserted).
_STRIKE_TAGS = {"s", "strike", "del"}
_STRIKE_STYLE = re.compile(r"text-decoration(?:-line)?\s*:[^;]*line-through", re.I)
_LETTER_OR_DIGIT = re.compile(r"[^\W_]")
_NON_TEXT_STRINGS = (Comment, Declaration, Doctype, ProcessingInstruction)
# Tags whose text a browser never draws in the page, wherever the parser places them.
NON_RENDERED_TAGS = frozenset({"title", "script", "style", "noscript"})
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none", re.I)
_STRUCTURAL_BOUNDARY = "\x00"


def separates_inline(tag: Tag) -> bool:
    """Whether a tag's content is set apart from the text around it by a space.

    Text in adjacent inline nodes joins as the source writes it, with a space only where
    the source has whitespace. A block, line break or table cell, a footnote marker (sup,
    sub, or raised by its style), a box laid out on its own (display block or inline-block,
    absolute position) and text after or before a padding or margin gap still separate
    their text from their neighbours'.

    A line fragment of a positioned line box is not set apart by its position:
    positioned_layout.space_between decides the space between it and its siblings.
    """

    name = (tag.name or "").lower()
    if name in _BLOCK_DESCENDANT_TAGS or name in _MARKER_TAGS:
        return True
    style = tag.get("style")
    if not style:
        return False
    style = str(style)
    if is_line_fragment(tag):
        style = ABSOLUTE_RE.sub("", style)
    return bool(_SEPARATE_STYLE.search(style))


def is_struck(tag: Tag) -> bool:
    """Whether a tag strikes its text through: <s>, <strike>, <del> or a line-through style."""

    if (tag.name or "").lower() in _STRIKE_TAGS:
        return True
    style = tag.get("style")
    return bool(style) and bool(_STRIKE_STYLE.search(str(style)))


def marks_struck_text(text: str) -> bool:
    """Whether struck text renders between strikethrough markers: it holds a letter or digit.

    A blacklined deletion such as "84" or "LIBOR" reads "~~84~~86". A struck full stop,
    bullet or dash is a formatting accident, not a deletion, and renders as plain text.
    """

    return bool(_LETTER_OR_DIGIT.search(text))


def join_struck_runs(left: str, right: str) -> str | None:
    """left + right as one struck run where a closing and an opening marker meet, else None.

    "~~Euro~~" + "~~currency~~" is "~~Eurocurrency~~": "~~~~" would close neither run.
    """

    if (
        left.endswith(STRIKE_MARKER) and right.startswith(STRIKE_MARKER)
        and len(left) > 2 * len(STRIKE_MARKER) and len(right) > 2 * len(STRIKE_MARKER)
    ):
        return left[:-len(STRIKE_MARKER)] + right[len(STRIKE_MARKER):]
    return None


@dataclass(frozen=True)
class InlineFragment:
    """A rendered text fragment with optional link and structural boundary.

    strike marks a strikethrough marker ("~~"), so the markers of two struck runs that meet
    can merge.
    """

    text: str
    href: str | None = None
    boundary: bool = False
    strike: bool = False


def _extend_fragments(fragments: list[InlineFragment], new: Sequence[InlineFragment]) -> None:
    """Append new fragments, merging two struck runs that meet: "~~Euro~~~~currency~~"."""

    if (
        fragments and new and fragments[-1].strike and new[0].strike
        and fragments[-1].href == new[0].href
    ):
        fragments.pop()
        new = new[1:]
    fragments.extend(new)


def _struck_fragments(fragments: list[InlineFragment], href: str | None) -> list[InlineFragment]:
    """Fragments between strikethrough markers, inside their leading and trailing whitespace.

    Struck text with no letter or digit (marks_struck_text) is returned unmarked.
    """

    texts = [index for index, fragment in enumerate(fragments) if not fragment.boundary]
    if not marks_struck_text("".join(fragments[index].text for index in texts)):
        return fragments
    first = next(index for index in texts if fragments[index].text.strip())
    last = next(index for index in reversed(texts) if fragments[index].text.strip())
    marked = list(fragments)
    tail = marked[last]
    body = tail.text.rstrip()
    marked[last:last + 1] = [
        replace(tail, text=body),
        InlineFragment(text=STRIKE_MARKER, href=href, strike=True),
        replace(tail, text=tail.text[len(body):]),
    ]
    head = marked[first]
    body = head.text.lstrip()
    marked[first:first + 1] = [
        replace(head, text=head.text[:len(head.text) - len(body)]),
        InlineFragment(text=STRIKE_MARKER, href=href, strike=True),
        replace(head, text=body),
    ]
    return [fragment for fragment in marked if fragment.text]


def _element_fragments(
    node: Tag,
    *,
    base_url: str | None = None,
    inherited_href: str | None = None,
    struck: bool = False,
) -> list[InlineFragment]:
    """A tag's fragments, between strikethrough markers when it strikes its text through.

    struck says an ancestor already marks the text, so a nested strike adds no markers.
    """

    strikes = not struck and is_struck(node)
    fragments = _inline_fragments(
        node, base_url=base_url, inherited_href=inherited_href, struck=struck or strikes
    )
    return _struck_fragments(fragments, inherited_href) if strikes else fragments


def _inline_fragments(
    node: Tag,
    *,
    base_url: str | None = None,
    inherited_href: str | None = None,
    struck: bool = False,
) -> list[InlineFragment]:
    """Walk a cell's descendants in DOM order without inventing inline spaces."""

    fragments: list[InlineFragment] = []
    previous = None
    for child in node.children:
        if isinstance(child, _NON_TEXT_STRINGS):
            continue
        if space_between(previous, child):
            fragments.append(InlineFragment(text=" ", boundary=True))
        previous = child
        if isinstance(child, NavigableString):
            text = str(child).replace("\xa0", " ").translate(_ZERO_WIDTH)
            if text:
                fragments.append(InlineFragment(text=text, href=inherited_href))
            continue
        if not isinstance(child, Tag):
            continue

        tag_name = child.name.lower()
        if tag_name in NON_RENDERED_TAGS:
            continue
        if _HIDDEN_STYLE.search(str(child.get("style") or "")):
            continue  # not drawn, as the stream skips it: "100<span hidden>999</span>" is "100"
        if separates_inline(child):
            fragments.append(InlineFragment(text=" ", boundary=True))
            if tag_name != "br":
                fragments.extend(
                    _element_fragments(
                        child,
                        base_url=base_url,
                        inherited_href=inherited_href,
                        struck=struck,
                    )
                )
            fragments.append(InlineFragment(text=" ", boundary=True))
            continue

        href = inherited_href
        if tag_name == "a":
            raw_href = child.get("href")
            if raw_href is not None:
                href = urljoin(base_url, raw_href) if base_url else raw_href
        _extend_fragments(
            fragments,
            _element_fragments(
                child,
                base_url=base_url,
                inherited_href=href,
                struck=struck,
            ),
        )
    return fragments


def _coalesce_same_href(fragments: Sequence[InlineFragment]) -> list[InlineFragment]:
    """Coalesce only adjacent, non-boundary fragments sharing the same href."""

    merged: list[InlineFragment] = []
    for fragment in fragments:
        if (
            merged
            and not merged[-1].boundary
            and not fragment.boundary
            and merged[-1].href == fragment.href
        ):
            previous = merged[-1]
            merged[-1] = InlineFragment(
                text=previous.text + fragment.text,
                href=previous.href,
            )
        else:
            merged.append(fragment)
    return merged


def _collapse_structural_whitespace(text: str) -> str:
    """Collapse whitespace introduced by block boundaries after rendering."""

    boundary = re.escape(_STRUCTURAL_BOUNDARY)
    text = re.sub(rf"\s*{boundary}(?:\s*{boundary})*\s*", " ", text)
    return text.replace(_STRUCTURAL_BOUNDARY, "")


def render_cell_content(cell: Tag, *, base_url: str | None = None) -> str:
    """Render visible table-cell content, retaining links as Markdown."""

    fragments = _coalesce_same_href(_element_fragments(cell, base_url=base_url))
    rendered: list[str] = []
    for fragment in fragments:
        if fragment.boundary:
            rendered.append(_STRUCTURAL_BOUNDARY)
            continue
        text = fragment.text.replace("|", r"\|")
        rendered.append(f"[{text}]({fragment.href})" if fragment.href else text)

    joined = "".join(rendered).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return _collapse_structural_whitespace(joined).strip()


def inline_text(node: Tag) -> str:
    """A node's text with its strings joined as the source writes them.

    Whitespace runs collapse to one space, and only source whitespace or a separating tag
    (separates_inline) puts a space between two strings: "2</span><span>0</span>%" reads
    "20%", where ``get_text(" ")`` reads "2 0 %". Zero-width characters are removed.
    """

    return " ".join(_raw_inline_text(node).split())


def _raw_inline_text(node: Tag) -> str:
    return "".join(fragment.text for fragment in _element_fragments(node))


def _separating_ancestor(node: Tag, other: Tag) -> bool:
    """Whether a separating tag encloses node but not other."""

    other_ancestors = {id(ancestor) for ancestor in other.parents}
    for ancestor in node.parents:
        if id(ancestor) in other_ancestors:
            return False
        if separates_inline(ancestor):
            return True
    return False


def _joins_inline(first: Tag, second: Tag) -> bool:
    """Whether second's text follows first's in the source with nothing between them.

    Nothing means no string (whitespace included) and no separating tag opened or closed
    between the end of first and the start of second.
    """

    if separates_inline(first) or separates_inline(second):
        return False
    if _separating_ancestor(first, second) or _separating_ancestor(second, first):
        return False
    last: PageElement = first
    while isinstance(last, Tag) and last.contents:
        last = last.contents[-1]
    cursor = last.next_element
    while cursor is not None and cursor is not second:
        if isinstance(cursor, NavigableString):
            if not isinstance(cursor, _NON_TEXT_STRINGS) and str(cursor):
                return False
        elif isinstance(cursor, Tag) and (
            separates_inline(cursor) or space_between(cursor.previous_sibling, cursor)
        ):
            return False
        cursor = cursor.next_element
    return cursor is second and not space_between(second.previous_sibling, second)


def inline_source_text(nodes: Sequence[Tag]) -> str:
    """Several source nodes' text, in their order, joined as the source joins them.

    Nodes that follow each other directly in the source join without a space, so the spans
    "2" and "0" of "or 2</span><span>0</span>%" read "20" here as in the output. Any other
    two nodes are separated by one space. Whitespace runs collapse to one space.
    """

    parts: list[str] = []
    previous: Tag | None = None
    for node in nodes:
        if previous is not None and not _joins_inline(previous, node):
            parts.append(" ")
        parts.append(_raw_inline_text(node))
        previous = node
    return " ".join("".join(parts).split())


def has_descendant(node: Tag, name: str) -> bool:
    """Whether a tag has a descendant tag with this name: ``node.find(name)`` without the
    cost of bs4's filter machinery, which dominates on tables with many cells. Strings
    and comments have no name (None), so only tags can match."""

    return any(child.name == name for child in node.descendants)


def extract_cell_text(td: Tag, *, base_url: str | None = None) -> str:
    """A td or th cell's text as the Markdown render reads it (the spec's extracted text).

    A cell with a link keeps it as Markdown (render_cell_content); any other cell reads as
    inline_text, its strings joined as the source writes them. A cell holding only
    an image reads as a bullet. The header-alignment check reads source cells through this
    same function, so its labels match the header line text R6 writes.
    """

    if has_descendant(td, "a"):
        text = render_cell_content(td, base_url=base_url)
    else:
        text = inline_text(td)
    if not text and has_descendant(td, 'img'):
        text = '●'  # or '•' depending on your BULLETS set
    return text


def _style(tag: Tag) -> dict[str, str]:
    """A tag's own style as it takes effect: the last value, unless one is "!important"."""

    style: dict[str, str] = {}
    important: set[str] = set()
    for declaration in str(tag.get("style") or "").lower().split(";"):
        name, _, value = (part.strip() for part in declaration.partition(":"))
        if _IMPORTANT.search(value):
            important.add(name)
        elif name in important:
            continue
        style[name] = _IMPORTANT.sub("", value)
    return style


def _direction(length: str) -> int | None:
    """-1, 0 or 1 for a CSS length below, at or above zero; None for anything else."""

    match = _LENGTH.fullmatch(length)
    if not match:
        return None
    return 0 if not float(match[2]) else -1 if match[1] == "-" else 1


def _moves_text(tag: Tag) -> int | None:
    """1 where a tag raises its text above the line, 0 where it leaves it, None if in doubt.

    A relative move and "vertical-align" count only with an effect: "vertical-align" moves
    inline text, not a block. "vertical-align:top" raises inline text in smaller type. A tag
    that lowers its text or takes it off the line is in doubt.
    """

    style = _style(tag)
    position = style.get("position", "static")
    if position not in ("static", "relative") or style.keys() & {"float", "transform", "translate"}:
        return None
    moved = 0
    if position == "relative":
        top = -(_direction(style["top"]) or 0) if "top" in style else 0
        if top < 0 or style.get("top", "auto") != "auto" and _direction(style["top"]) is None:
            return None
        if not top and _direction(style.get("bottom", "0")) != 0:
            return None
        moved = top
    if style.get("display", "block" if tag.name in _BLOCK_TAGS else "inline") != "inline":
        return moved
    alignment = style.get("vertical-align", {"sup": "super", "sub": "sub"}.get(tag.name, "baseline"))
    if alignment == "super" or (
        alignment in ("top", "text-top")
        and (
            tag.name == "sup"
            or "display" in style
            and bool(_SMALLER_SIZE.fullmatch(style.get("font-size", "")))
        )
    ):
        return 1
    if tag.name == "sup" and _direction(alignment) == 1:
        return 1
    if alignment in ("baseline", "top", "text-top") or _direction(alignment) == 0:
        return moved
    return None


def _is_raised(cell: Tag) -> bool:
    """Whether all visible text of a cell is raised above the line, and nothing lowers it."""

    found = False
    for string in cell.find_all(string=True):
        if isinstance(string, _NON_TEXT_STRINGS) or not visible_text(str(string)):
            continue
        moves: list[int | None] = []
        for tag in string.parents:
            if tag is cell:
                break
            moves.append(_moves_text(tag))
        if None in moves or 1 not in moves:
            return False
        found = True
    return found


def _type_size(string: NavigableString) -> float | None:
    """The type size of a text in points, None if in doubt; 12 where nothing sets one."""

    root: Tag | None = None
    classes = False
    for root in string.parents:
        style = _style(root)
        if "font-size" in style:
            size = _TYPE_SIZE.fullmatch(style["font-size"])
            return float(size[1]) * (0.75 if size[2] == "px" else 1) if size else None
        if _sets_other_size(root):
            return None
        classes = classes or bool(root.get("class"))
    # A class or a stylesheet may set the size too.
    return None if classes or root is None or root.find("style") else 12


def _sets_other_size(tag: Tag) -> bool:
    """Whether a tag sets a type size in a way that is not read: "font:9pt Arial", <small>."""

    return (
        "font" in _style(tag)
        or tag.name in ("small", "big")
        or tag.name == "font" and bool(tag.get("size"))
    )


def _is_in_small_type(cell: Tag, row: Tag) -> bool:
    """Whether all text of a cell is set clearly smaller than the text on the line in its row.

    A <sup> without a size of its own is smaller. Text moved up in the size of its row is a
    number that is set a little higher, not a note mark.
    """

    def visible(within: Tag) -> list[NavigableString]:
        return [
            string for string in within.find_all(string=True)
            if not isinstance(string, _NON_TEXT_STRINGS) and visible_text(str(string))
        ]

    def moved(string: NavigableString, within: Tag) -> bool:
        return any(_moves_text(tag) == 1 for tag in takewhile(lambda tag: tag is not within, string.parents))

    others = [
        _type_size(string)
        for other in row.find_all(["td", "th"], recursive=False)
        if other is not cell
        for string in visible(other)
        if not moved(string, other)
    ]
    for string in visible(cell):
        own = next(
            (
                tag for tag in takewhile(lambda tag: tag is not cell, string.parents)
                if tag.name == "sup" or "font-size" in _style(tag) or _sets_other_size(tag)
            ),
            None,
        )
        if own is None:
            return False
        size = _style(own).get("font-size")
        if size is None:
            if _sets_other_size(own):
                return False
            continue
        if size.endswith("%"):
            # A row that is set in such a share as a whole says nothing, so no size may be in doubt.
            if None in others or not _SMALLER_SIZE.fullmatch(size) or float(size[:-1]) > _SMALL_PERCENT:
                return False
            continue
        points = _type_size(string)
        if points is None or not others or any(
            other is None or points > other * _SMALL_SHARE for other in others
        ):
            return False
    return True


def _is_xbrl_number(tag: Tag) -> bool:
    return tag.name.lower() in ("ix:nonfraction", "ix:fraction", "nonfraction", "fraction")


def is_note_mark(td: Tag, text: str) -> bool:
    """Whether a cell holds one raised note mark, "(1)", and nothing else.

    Only raised and smaller type tells the mark from a loss of 1. It tells nothing where
    another text of the row is raised as a whole too: then the row is set that way. A number
    tagged as XBRL data is an amount.
    """

    if not NOTE_MARK.fullmatch(visible_text(text)):
        return False
    if td.find(_is_xbrl_number) or td.find_parent(_is_xbrl_number):
        return False
    row = td.find_parent("tr")
    if row is None or not _is_raised(td) or not _is_in_small_type(td, row):
        return False
    return not any(
        _is_raised(other) and not NOTE_MARK.fullmatch("".join(visible_text(other.get_text()).split()))
        for other in row.find_all(["td", "th"], recursive=False)
        if other is not td
    )


def joined_note_marks(table: Tag) -> set[int]:
    """The ids of the cells whose note mark the table's layout joins to the figure before it."""

    if not any(
        is_note_mark(cell, "".join(visible_text(cell.get_text()).split()))
        for cell in table.find_all(["td", "th"])
    ):
        return set()
    return TableParser(table).joined_marks


def _escape_table_pipes(text: str) -> str:
    """Escape visible, unescaped pipes without changing Markdown link URLs."""

    output: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == "[":
            close_label = text.find("](", index + 1)
            if close_label != -1:
                close_url = text.find(")", close_label + 2)
                if close_url != -1:
                    output.append(text[index : close_url + 1])
                    index = close_url + 1
                    continue
        if text[index] == "|" and (index == 0 or text[index - 1] != "\\"):
            output.append(r"\|")
        else:
            output.append(text[index])
        index += 1
    return "".join(output)


@lru_cache(maxsize=1)
def _snapshot_hidden_rule() -> Callable[[Tag], bool]:
    """xlsx_tables._hidden, the snapshot builder's rule for a hidden element.

    Imported on first use: xlsx_tables imports this module.
    """

    from sec2md.xlsx_tables import _hidden

    return _hidden


def _grid_hidden_within(node: Tag, table: Tag, known: dict) -> bool:
    """Whether a row or cell is grid-hidden: the snapshot builder's rule holds for it or
    for an ancestor inside the table (spec "Grid-hidden").

    known memoizes, across one table's rows and cells, the answer per element id and the
    rule's verdict per (style attribute, hidden attribute present): the rule reads only
    those two attributes, and most cells of a table share their style.
    """

    hidden = _snapshot_hidden_rule()
    chain: list[Tag] = []
    current: Tag | None = node
    inherited = False
    while current is not None and current is not table:
        found = known.get(id(current))
        if found is not None:
            inherited = found
            break
        chain.append(current)
        current = current.parent
    for element in reversed(chain):
        if not inherited:
            attributes = element.attrs
            key = (attributes.get("style"), "hidden" in attributes)
            verdict = known.get(key)
            if verdict is None:
                verdict = known[key] = hidden(element)
            inherited = verdict
        known[id(element)] = inherited
    return inherited


def _descendants_named(node: Tag, names: tuple[str, ...]) -> list[Tag]:
    """The descendant tags with one of these names, in document order: ``node.find_all``
    without the cost of bs4's filter machinery."""

    return [child for child in node.descendants if child.name in names]


def _outside_every_cell(nested: Tag, table: Tag) -> bool:
    """Whether a table nested in ``table`` sits in a row but outside every cell of that row:
    lxml keeps a ``<table>`` placed directly in a ``<tr>``, or in a wrapper there, inside that
    row (spec "Source cell", revision 18). Its nearest row or cell ancestor is then the row;
    for a table nested inside a cell it is the cell.
    """

    node = nested.parent
    while node is not None and node is not table:
        if node.name == "tr":
            return True
        if node.name in ("td", "th"):
            return False
        node = node.parent
    return False


def _own_table(tr: Tag) -> Tag | None:
    """The table a tr belongs to: its nearest table ancestor."""

    node = tr.parent
    while node is not None and node.name != "table":
        node = node.parent
    return node


def _cell_value(text: str, *, policy: StructuralPolicy = LEGACY) -> str:
    """The cell text a structural rule reads: visible text under EXTENDED (R3.1)."""

    if policy is EXTENDED:
        return visible_text(text)
    return text.strip()


def _origin_cells(
    grid: Sequence[Sequence[Optional["GridCell"]]],
) -> list[list[OriginCell | None]]:
    """The neutral R0 grid: each origin slot's text and th markup, None where a span covers it."""

    return [
        [
            None if cell is None or cell.is_spanning else OriginCell(cell.cell.text, cell.cell.header)
            for cell in row
        ]
        for row in grid
    ]


def _marker_class(
    value: str,
    *,
    policy: StructuralPolicy = LEGACY,
    label: bool = False,
) -> StructuralColumn | None:
    """The structural marker class of one whole, stripped cell text.

    ``label`` says the cell lies in R0's label column. There, under EXTENDED, only "$" is a
    currency marker, which keeps main's rule: a row label such as "EUR" or "JPY" is text
    (R4, revision 17). LEGACY ignores it.
    """

    if policy is EXTENDED:
        text = _footnoted_marker(value)[0]
        marker_class = EXTENDED_MARKERS.get(text)
        if label and marker_class == "currency" and text != "$":
            return None
        return marker_class
    return STRUCTURAL_MARKERS.get(value)


def _footnoted_marker(value: str) -> tuple[str, str]:
    """(marker, footnote references) of an EXTENDED cell's visible text (spec 2026-10-24 D8).

    ")% (3)" is (")%", "(3)"); any other text is (text, "").
    """

    text = visible_text(value)
    match = _FOOTNOTED_CLOSE_MARKER.match(text)
    if match:
        return match.group(1), " ".join(match.group(2).split())
    return text, ""


def _classify_structural_column(
    values: Sequence[str],
    *,
    policy: StructuralPolicy = LEGACY,
    label: bool = False,
) -> StructuralColumn | None:
    """Classify a column only when its marker evidence is uniform.

    LEGACY needs the marker repeated; EXTENDED accepts a single marker (R3.4), which
    final validation must still accept. ``label`` marks R0's label column (_marker_class).
    """

    nonempty = [text for text in (_cell_value(value, policy=policy) for value in values) if text]
    if len(nonempty) < (1 if policy is EXTENDED else 2):
        return None
    classes = {_marker_class(value, policy=policy, label=label) for value in nonempty}
    if None in classes or len(classes) != 1:
        return None
    return cast(StructuralColumn, classes.pop())


@dataclass
class Cell:
    """A single cell in a table, potentially containing XBRL data"""
    text: str
    rowspan: int = 1
    colspan: int = 1
    header: bool = False  # a th element (R0's explicit header rows)
    node: Optional[Tag] = field(default=None, repr=False, compare=False)
    note_mark: bool = field(default=False, repr=False, compare=False)  # one raised "(1)"

    def __bool__(self) -> bool:
        return bool(self.text.strip())

    def __repr__(self) -> str:
        return f"Cell(text={self.text!r}, rowspan={self.rowspan}, colspan={self.colspan})"


class GridCell:
    """A cell in the final grid, possibly part of a spanning cell"""

    def __init__(self, cell: Cell, is_spanning: bool = False):
        self.cell = cell
        self.is_spanning = is_spanning

    @property
    def text(self) -> str:
        return self.cell.text if not self.is_spanning else ""

    def __bool__(self) -> bool:
        return bool(self.text.strip())

    def __repr__(self) -> str:
        return f"GridCell(cell={self.cell!r}, is_spanning={self.is_spanning})"


# An amount, not the number of a note: digits with a separator, a "%" or a currency sign, three
# digits, or a length of time.
_AMOUNT = re.compile(
    rf"\d[.,]\d|\d{{3}}|\d\)?\s*%|{CURRENCY_PATTERN}\W*\d|\d\s*(?:years?|months?|days?)\b", re.I
)
# A number no label holds: behind a currency, in groups of three, or with a decimal.
_NO_LABEL_NUMBER = re.compile(rf"{CURRENCY_PATTERN}\s*\d|\d,\d{{3}}(?!\d)|\d\.\d", re.I)
_LENGTH_OF_TIME = re.compile(
    r"\d+(?:\.\d+)?(?:\s*(?:[-–—]|to)\s*\d+(?:\.\d+)?)?\s*(?:years?|months?|days?)", re.I
)
# Type or a link that sets a text apart from the line, as a reference to a note is set.
_REFERENCE_STYLE = re.compile(
    r"vertical-align\s*:\s*(?:super|text-top|top|\+?\d*\.?\d*[1-9])|position\s*:\s*relative", re.I
)
_NOTE_NUMBER = re.compile(r"\W*notes?\W*\d+\W*", re.I)
# Words that stand in place of a figure, so they are no label over a column.
_NO_LABEL = re.compile(r"n\W*/?\W*(?:a|m)\W*|nil|none|notes?\W*\d+\W*|\W*\w\W*", re.I)


def _is_amount(text: str) -> bool:
    """Whether a text is one amount or range of amounts, and not possibly a note's number."""

    text = visible_text(text)
    return bool(
        _AMOUNT.search(text) and (is_complete_number(text) or _LENGTH_OF_TIME.fullmatch(text))
    )


def _text_on_the_line(cell: Cell) -> str:
    """The text of a cell without what is raised or linked, which may refer to a note.

    "US$<sup>(1)</sup>" is a currency label and no amount of 1; a cell that holds only
    "<sup>(101)</sup>" or a linked "10.1" has no amount either.
    """

    if cell.node is None:
        return visible_text(cell.text)
    texts: list[str] = []
    for string in cell.node.find_all(string=True):
        if isinstance(string, _NON_TEXT_STRINGS):
            continue
        for tag in string.parents:
            if tag is cell.node:
                texts.append(str(string))
                break
            if (
                tag.name == "sup"
                or (tag.name == "a" and tag.get("href"))
                or _REFERENCE_STYLE.search(str(tag.get("style") or ""))
            ):
                break
    return " ".join(visible_text("".join(texts)).split())


@dataclass(frozen=True)
class BodySlot:
    """One output column's body text in one source row, with the source cells it holds."""

    text: str = ""
    cells: tuple[Cell, ...] = ()


@dataclass
class OutputColumn:
    """An output column and its membership in source-grid columns (spec R1-R3).

    Owning members carry header ownership. Marker members are marker columns the
    structural pass removed; they feed body text and never own a header.
    """

    owners: list[int]
    markers: list[int]
    slots: list[BodySlot]


def _contains_cells(container: Sequence[Cell], cells: Sequence[Cell]) -> bool:
    """Whether every cell is among container, compared by source-cell identity."""

    return all(any(cell is held for held in container) for cell in cells)


# A Markdown link's destination, as render_cell_content writes it: "[label](destination)".
_LINK_DESTINATION = re.compile(r"!?\[[^\]]*\]\(([^)]*)\)")


def _header_key(text: str) -> tuple[str, tuple[str, ...]]:
    """Header text for R6's equality test: the visible text (whitespace collapsed, case
    folded) and the link destinations, so equal labels with different links are both kept."""

    return " ".join(visible_text(text).split()).casefold(), tuple(_LINK_DESTINATION.findall(text))


@dataclass(frozen=True)
class TableHeaderRecord:
    """What one render wrote as a table's header line (spec R6a's inputs).

    header_line is the exact Markdown header line written, or None when it holds no text.
    header_source counts the numeric tokens of the header-zone source cells, each cell
    once, joined in document order with single spaces and tokenized once with strict's
    tokenizer in both of strict's source-pool readings, ``get_text(" ", strip=True)`` and
    ``inline_text``; each token counts as often as the larger reading has it.
    header_capacity multiplies each cell's own tokens by the number of output columns
    whose header that cell covers. Counts are sorted (token, count) pairs.
    header_cells lists the same header-zone cells that have text, in document order, as
    (text, output columns whose header the cell covers), so an independent consumer can
    tokenize them its own way.
    """

    header_line: str | None
    header_source: tuple[tuple[str, int], ...] = ()
    header_capacity: tuple[tuple[str, int], ...] = ()
    header_cells: tuple[tuple[str, int], ...] = ()


class TableParser:
    """A table within a filing document"""

    def __init__(self, table_element: Tag, *, base_url: str | None = None):
        """
        Initialize table from a BS4 table tag

        Args:
            table_element: The specific table BS4 tag
        """
        if not isinstance(table_element, Tag) or table_element.name != 'table':
            raise ValueError("table_element must be a table tag")

        self.table_element = table_element
        self.base_url = base_url
        # Set by each to_markdown() call; None until a render writes a table.
        self.header_record: TableHeaderRecord | None = None
        # Whether a table nested in a row outside every cell is folded into that row in a way
        # that changes the rows (set by _extract_cells): a row reads one of its visible cells,
        # or one of its own rows that was read before revision 18 (not grid-hidden, with a td
        # or th, kept empty when every cell is grid-hidden) is no longer a row. Such a table
        # is never a list table, and its grid is sized by placement.
        self._folds_a_table_outside_cells = False
        # The ids of the source cells whose note mark joined a figure (_join_note_marks).
        self.joined_marks: set[int] = set()

        self.cells = self._extract_cells()
        self.grid = self._create_grid()

    def _extract_cells(self) -> List[List[Cell]]:
        """Source cells by row: every td and th that is not grid-hidden (spec "Source cell").

        Grid-hidden rows and cells are left out before placement, so spans and positions
        are those a reader sees, as in the snapshot builder and the checker's placed grid.
        A row reads every td and th beneath it. A table nested in a row outside every cell
        is therefore read once, in that row: its own rows are not enumerated (revision 18).
        A table nested inside a cell keeps its rows.
        """
        rows = []
        hidden: dict = {}
        nodes = _descendants_named(self.table_element, ("tr", "table"))
        trs = [node for node in nodes if node.name == "tr"]
        outside_cells: set[int] = set()
        removed: list[Tag] = []
        if len(trs) != len(nodes):
            outside = [
                node for node in nodes
                if node.name == "table" and _outside_every_cell(node, self.table_element)
            ]
            if outside:
                tables = {id(node) for node in outside}
                owned = [(tr, id(_own_table(tr)) in tables) for tr in trs]
                removed = [tr for tr, folded in owned if folded]
                trs = [tr for tr, folded in owned if not folded]
                outside_cells = {
                    id(cell) for node in outside for cell in _descendants_named(node, ("td", "th"))
                }
        for tr in trs:
            if _grid_hidden_within(tr, self.table_element, hidden):
                continue
            row = []
            cells = _descendants_named(tr, ("td", "th"))
            if cells and all(_grid_hidden_within(td, self.table_element, hidden) for td in cells):
                # Every cell is grid-hidden: the row stays, empty, so spans from the rows
                # above still end on it, as in the snapshot builder.
                rows.append(row)
                continue
            for td in cells:
                if _grid_hidden_within(td, self.table_element, hidden):
                    continue
                text = extract_cell_text(td, base_url=self.base_url)
                rowspan = self._safe_parse_int(td.get('rowspan'))
                colspan = self._safe_parse_int(td.get('colspan'))
                row.append(Cell(text=text, rowspan=rowspan, colspan=colspan,
                                header=td.name == "th", node=td,
                                note_mark=is_note_mark(td, text)))
            if row:
                rows.append(row)
        if outside_cells:
            self._folds_a_table_outside_cells = any(
                id(cell.node) in outside_cells for row in rows for cell in row
            ) or any(
                not _grid_hidden_within(tr, self.table_element, hidden)
                and _descendants_named(tr, ("td", "th"))
                for tr in removed
            )
        return rows or [[Cell(text="")]]

    @staticmethod
    def _safe_parse_int(value: str, default: int = 1) -> int:
        """Safely parse an integer value, returning default if parsing fails"""
        try:
            if not value or not isinstance(value, str):
                return default
            cleaned = ''.join(c for c in value if c.isdigit())
            return int(cleaned) if cleaned else default
        except (ValueError, TypeError):
            return default

    def _placed_width(self) -> int:
        """The grid width that places every cell: the furthest column a cell reaches when
        each row's cells skip the slots that rowspans from the rows above take, exactly as
        _create_grid places them."""
        height = len(self.cells)
        taken: set[tuple[int, int]] = set()
        width = 0
        for i, row in enumerate(self.cells):
            col = 0
            for cell in row:
                while (i, col) in taken:
                    col += 1
                taken.add((i, col))
                for r in range(min(cell.rowspan, height - i)):
                    taken.update((i + r, col + c) for c in range(cell.colspan))
                width = max(width, col + max(cell.colspan, 1))
                col += cell.colspan
        return width

    def _create_grid(self) -> List[List[GridCell]]:
        """Build the source grid, decide row roles (R0) and merge columns with membership.

        The source grid (span expansion plus ``_clean_grid``) and the row roles are kept
        unchanged for the whole render; every later rule refers to their coordinates.
        """
        self.source_grid: List[List[Optional[GridCell]]] = []
        self.roles = row_roles([])
        self.columns: list[OutputColumn] = []
        # The first source column of each cell and the one behind it, empty columns included.
        self._places: dict[int, tuple[int, int]] = {}
        if not self.cells:
            return []

        # Calculate grid dimensions
        max_cols = max(sum(cell.colspan for cell in row) for row in self.cells)
        if self._folds_a_table_outside_cells:
            # A row reading a nested table is wider than its markup, and a nested row that is
            # no longer a row no longer ends the rowspans above it. Either can push cells past
            # the widest row's colspan sum, where the loop below would drop them (revision 18).
            max_cols = max(max_cols, self._placed_width())
        grid = [[None for _ in range(max_cols)] for _ in range(len(self.cells))]

        for i, row in enumerate(self.cells):
            col = 0
            for cell in row:
                # Find next empty cell
                while col < max_cols and grid[i][col] is not None:
                    col += 1

                if col >= max_cols:
                    break

                grid[i][col] = GridCell(cell)
                self._places[id(cell)] = (col, col + cell.colspan)

                for r in range(cell.rowspan):
                    for c in range(cell.colspan):
                        if r == 0 and c == 0:  # Skip main cell
                            continue
                        ri, ci = i + r, col + c
                        if ri < len(grid) and ci < max_cols:
                            grid[ri][ci] = GridCell(cell, is_spanning=True)

                col += cell.colspan

        self.source_grid = self._clean_grid(grid)
        self.roles = row_roles(_origin_cells(self.source_grid))
        self.columns = self._merge_grid(
            self.source_grid, self.roles.header_rows, policy=EXTENDED
        )
        self.columns = self._join_note_marks(self.source_grid, self.roles, self.columns)
        return self._output_grid()

    def _join_note_marks(
        self,
        grid: List[List[Optional[GridCell]]],
        roles: table_roles.RowRoles,
        columns: Sequence[OutputColumn],
    ) -> list[OutputColumn]:
        """Merge each column of raised note marks into the column of figures on its left.

        This comes after every heading and column is settled, so a mark changes none of
        them. A column is merged whole or stays as it is (_holds_only_notes).
        """

        joined: list[OutputColumn] = []
        for column in columns:
            slots = joined and self._slots_with_notes(grid, roles, joined[-1], column)
            if slots:
                figures = joined[-1]
                self.joined_marks.update(
                    id(cell.node) for slot in column.slots for cell in slot.cells if cell.note_mark
                )
                joined[-1] = OutputColumn(
                    figures.owners + column.owners, figures.markers + column.markers, slots
                )
            else:
                joined.append(column)
        return joined

    def _slots_with_notes(
        self,
        grid: List[List[Optional[GridCell]]],
        roles: table_roles.RowRoles,
        figures: OutputColumn,
        column: OutputColumn,
    ) -> list[BodySlot] | None:
        """The figures with the notes of the next column behind them; None if it has more to it.

        Each text of the column must be a raised mark behind a complete figure, with no "%"
        or ")" still to come, or the plain ")" or "%" that completes the figure. A mark in
        place of a figure, a date, words or a figure in any row show that the column has a use
        of its own. So does a heading that does not stand over the figures too, or a cell that
        reaches under such a heading (_stands_behind) or into a column with other texts.
        Without any heading nothing tells a column of notes from one.
        """

        if roles.label_column in figures.owners or not any(
            visible_text(cell.text)
            for row in roles.header_rows
            for cell in self._header_cells(grid, figures.owners, row)
        ):
            return None
        if not all(
            _contains_cells(
                self._header_cells(grid, figures.owners, row),
                self._header_cells(grid, column.owners, row),
            )
            for row in roles.header_rows
        ):
            return None
        own = {*figures.owners, *figures.markers, *column.owners, *column.markers}
        others = {
            index
            for index in range(len(grid[0]))
            if index not in own
            and any(
                slots[index] is not None and slots[index].cell.text.strip()
                for row, slots in enumerate(grid)
                if row not in roles.header_rows
            )
        }
        slots: list[BodySlot] = []
        marked = False
        for row, (figure, added) in enumerate(zip(figures.slots, column.slots)):
            if not added.text:
                slots.append(figure)
                continue
            if not figure.cells or figure.cells[0].note_mark:
                return None
            if any(cell.rowspan != 1 for cell in added.cells):
                return None  # it stands beside several rows, and nothing tells which is meant
            if not self._stands_behind(
                grid, roles.header_rows, row, figure.cells, added.cells, others
            ):
                return None
            if len(added.cells) == 1 and added.cells[0].note_mark:
                if not table_roles.is_complete_number(figure.text) or self._figure_goes_on(
                    grid[row], added
                ):
                    return None
                text = f"{figure.text} {added.text}"
                marked = True
            elif visible_text(added.text) == added.text and added.text in (")", "%", ")%"):
                text = self._join_structural_text([], figure.text, [added.text], policy=EXTENDED)
                if not table_roles.is_complete_number(text):
                    return None
            else:
                return None
            slots.append(BodySlot(text, figure.cells + added.cells))
        return slots if marked else None

    def _stands_behind(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        row: int,
        figure: Sequence[Cell],
        added: Sequence[Cell],
        others: set[int],
    ) -> bool:
        """Whether cells follow a figure in its row and stand under none but its headings.

        No other text may stand between them, also none that reaches down from a row above.
        A mark may start beside a heading, or beside the figures of the next column, and reach
        that far: then it stands for a value there. The others are the columns with such texts.
        """

        def covers(cells: Sequence[Cell]) -> list[int]:
            return [
                index
                for index, slot in enumerate(grid[row])
                if slot is not None and any(slot.cell is cell for cell in cells)
            ]

        mine, theirs = covers(figure), covers(added)
        if not mine or not theirs or mine[-1] >= theirs[0] or others & {*theirs}:
            return False
        between = (grid[row][index] for index in range(mine[-1] + 1, theirs[0]))
        if any(slot is not None and slot.cell.text.strip() for slot in between):
            return False
        return all(
            _contains_cells(
                self._header_cells(grid, mine, header), self._header_cells(grid, theirs, header)
            )
            for header in header_rows
        )

    @staticmethod
    def _figure_goes_on(row: Sequence[Optional[GridCell]], mark: BodySlot) -> bool:
        """Whether a "%" or ")" still open for the figure follows a mark and further marks."""

        at = max(
            index for index, slot in enumerate(row)
            if slot is not None and slot.cell is mark.cells[0]
        )
        following = next(
            (s for s in row[at + 1 :] if s is not None and s and not s.cell.note_mark), None
        )
        return (
            following is not None
            and _marker_class(following.text.strip(), policy=EXTENDED) in _CLOSE_SIDE
        )

    def _should_merge_cells(
        self,
        val1: Optional[GridCell],
        val2: Optional[GridCell],
        *,
        policy: StructuralPolicy = LEGACY,
        label: bool = False,
    ) -> bool:
        """Check if two cells should be merged based on the rules.

        ``label`` says val1 is R0's label-column cell, where only "$" is a currency
        marker under EXTENDED (_marker_class).
        """
        s1 = _cell_value(val1.text, policy=policy) if val1 is not None else ""
        s2 = _cell_value(val2.text, policy=policy) if val2 is not None else ""

        # Handle empty cells
        if not s1 or not s2:
            return True

        if self.is_footnote(s2):
            return True

        if _marker_class(s1, policy=policy, label=label) == "currency":
            return True

        if s2 == '%':
            return True

        return False

    @staticmethod
    def is_footnote(text: str) -> bool:
        """Check if string is a number or letter within square brackets and nothing else, e.g., [1], [b]"""
        pattern = r'^\[[a-zA-Z0-9]+\]$'
        return bool(re.match(pattern, text))

    @staticmethod
    def _clean_grid(grid: List[List[GridCell]]) -> List[List[GridCell]]:
        """Drop rows and columns that contain only empty cells (no text and no XBRL data)"""
        if not grid:
            return grid

        rows_to_keep = [
            i for i, row in enumerate(grid)
            if any(
                cell is not None and cell.text.strip()
                for cell in row
            )
        ]

        columns_to_keep = [
            j for j in range(len(grid[0]))
            if any(
                grid[i][j] is not None and
                (grid[i][j].text.strip())
                for i in range(len(grid))
            )
        ]

        filtered_grid = [
            [grid[i][j] for j in columns_to_keep]
            for i in rows_to_keep
        ]

        return filtered_grid

    @staticmethod
    def _numeric_token(value: str, *, policy: StructuralPolicy = LEGACY) -> str | None:
        """Validate one complete rebuilt numeric token under a structural policy.

        EXTENDED reads visible text, strips one leading currency marker of the closed list
        and accepts leading-dot decimals (R3.3, R4). The result is for validation only;
        strict's normalize_numeric_token is unchanged.
        """

        if policy is EXTENDED:
            text = _CURRENCY_PREFIX.sub(r"\1", visible_text(value), count=1)
            return normalize_numeric_token(_LEADING_DOT.sub("0.", text))
        return normalize_numeric_token(value)

    @staticmethod
    def _is_numeric_fragment(value: str, *, policy: StructuralPolicy = LEGACY) -> bool:
        """Return whether a cell contains a complete or accounting numeric fragment."""

        if policy is EXTENDED:
            value = _CURRENCY_PREFIX.sub(r"\1", visible_text(value), count=1).strip()
        if TableParser._numeric_token(value, policy=policy) is not None:
            return True
        if value.startswith("(") and not value.endswith(")"):
            return TableParser._numeric_token(value[1:].strip(), policy=policy) is not None
        if value.endswith(")") and not value.startswith("("):
            return TableParser._numeric_token(value[:-1].strip(), policy=policy) is not None
        return False

    @staticmethod
    def _body_start(grid: List[List[GridCell]], *, policy: StructuralPolicy = LEGACY) -> int:
        """Skip leading nonnumeric header rows before classifying structural columns."""

        body_start = 1
        while body_start < len(grid) - 1:
            if any(
                TableParser._is_numeric_fragment(cell.text, policy=policy)
                for cell in grid[body_start]
                if cell is not None and cell.text.strip()
            ):
                break
            body_start += 1
        return body_start

    def _body_rows(
        self,
        grid: List[List[GridCell]],
        *,
        policy: StructuralPolicy = LEGACY,
    ) -> Sequence[int]:
        """Rows the careful marker merge reads as body: R0's body rows under EXTENDED (R3.2)."""

        if policy is EXTENDED:
            # The Markdown render decided the roles of its source grid once (R0); any other
            # grid (a bare parser's) gets its own.
            if grid is getattr(self, "source_grid", None):
                roles = self.roles
            else:
                roles = row_roles(_origin_cells(grid))
            return tuple(row for row in range(len(grid)) if roles.role(row) == "body")
        return range(self._body_start(grid, policy=policy), len(grid))

    def _label_column(
        self,
        grid: List[List[GridCell]],
        *,
        policy: StructuralPolicy = LEGACY,
    ) -> int | None:
        """R0's label column under EXTENDED (R4, revision 17); None under LEGACY or for an
        empty grid, so LEGACY never reads it."""

        if policy is not EXTENDED:
            return None
        if grid is getattr(self, "source_grid", None):
            return self.roles.label_column
        return row_roles(_origin_cells(grid)).label_column

    @staticmethod
    def _holds_label_cell(
        grid: Sequence[Sequence[Optional[GridCell]]],
        label_column: int | None,
        slot: BodySlot,
        row: int,
    ) -> bool:
        """Whether a body slot holds R0's label-column cell of its row, by identity."""

        if label_column is None:
            return False
        source = grid[row][label_column]
        if source is None or source.is_spanning:
            return False
        return any(cell is source.cell for cell in slot.cells)

    @staticmethod
    def _structural_target(
        column: int,
        marker_class: StructuralColumn,
    ) -> int:
        if marker_class in {"currency", "open_paren"}:
            return column + 1
        return column - 1

    def _safe_structural_actions(
        self,
        grid: List[List[GridCell]],
        *,
        policy: StructuralPolicy = LEGACY,
    ) -> dict[int, dict[int, int]]:
        """Find column removals whose fully rebuilt rows are numeric tokens."""

        if not grid or not grid[0]:
            return {}

        column_count = len(grid[0])
        body_rows = self._body_rows(grid, policy=policy)
        # R4, revision 17: in R0's label column only "$" is a currency marker.
        label_column = self._label_column(grid, policy=policy)
        values_by_column = {
            column: [
                grid[row][column].text if grid[row][column] is not None else ""
                for row in body_rows
            ]
            for column in range(column_count)
        }
        candidate_actions: dict[int, dict[int, int]] = {}

        for column, values in values_by_column.items():
            label = column == label_column
            marker_class = _classify_structural_column(values, policy=policy, label=label)
            nonempty = [
                text for text in (_cell_value(value, policy=policy) for value in values) if text
            ]
            if marker_class is None:
                classes = [_marker_class(value, policy=policy, label=label) for value in nonempty]
                legacy_mixed = (
                    set(classes) == {"currency", "close_paren"}
                    and classes.count("currency") >= 2
                    and classes.count("close_paren") >= 2
                )
                # EXTENDED (spec 2026-10-24 D8): ")%" and "%" both join the value on their
                # left, so a column holding only these merges row by row.
                close_mixed = policy is EXTENDED and set(classes) == _CLOSE_SIDE
                if not (legacy_mixed or close_mixed):
                    continue

            row_actions: dict[int, int] = {}
            for row in body_rows:
                cell = grid[row][column]
                value = _cell_value(cell.text, policy=policy) if cell is not None else ""
                if not value:
                    continue
                row_marker_class = marker_class or cast(
                    StructuralColumn, _marker_class(value, policy=policy, label=label)
                )
                target = self._structural_target(column, row_marker_class)
                if not 0 <= target < column_count:
                    row_actions = {}
                    break
                target_value = grid[row][target].text if grid[row][target] else ""
                if not self._is_numeric_fragment(target_value, policy=policy):
                    row_actions = {}
                    break
                row_actions[row] = target
            if row_actions:
                candidate_actions[column] = row_actions

        actions = self._validated_structural_actions(grid, candidate_actions, policy=policy)

        # The legacy NVIDIA table has two repeated close-marker columns and
        # at least one validated currency column, followed by one final close
        # marker. Keep this exception explicit and require the paired numeric
        # token to validate as well.
        repeated_close_columns = {
            column
            for column in actions
            if _classify_structural_column(values_by_column[column], policy=policy) == "close_paren"
        }
        currency_columns = {
            column
            for column in actions
            if _classify_structural_column(values_by_column[column], policy=policy) == "currency"
        }
        if len(repeated_close_columns) < 2 or not currency_columns:
            return actions

        for column, values in values_by_column.items():
            nonempty = [
                text for text in (_cell_value(value, policy=policy) for value in values) if text
            ]
            if column in actions or len(nonempty) != 1 or column != column_count - 1:
                continue
            marker_class = _marker_class(nonempty[0], policy=policy)
            if marker_class != "close_paren":
                continue
            row = next(
                row
                for row in body_rows
                if grid[row][column] is not None
                and _cell_value(grid[row][column].text, policy=policy)
            )
            target = self._structural_target(column, marker_class)
            target_cell = grid[row][target]
            target_value = (
                _cell_value(target_cell.text, policy=policy) if target_cell is not None else ""
            )
            if not target_value.startswith("("):
                continue
            if self._numeric_token(f"{target_value})", policy=policy) is None:
                continue
            trial_actions = dict(actions)
            trial_actions[column] = {row: target}
            validated = self._validated_structural_actions(grid, trial_actions, policy=policy)
            if column in validated:
                actions = validated

        return actions

    def _validated_structural_actions(
        self,
        grid: List[List[GridCell]],
        actions: dict[int, dict[int, int]],
        *,
        policy: StructuralPolicy = LEGACY,
    ) -> dict[int, dict[int, int]]:
        """Keep only actions whose complete rebuilt numeric token is valid."""

        while actions:
            invalid_sources: set[int] = set()
            for source, source_actions in actions.items():
                for row, target in source_actions.items():
                    prefixes: list[str] = []
                    suffixes: list[str] = []
                    for other_source, other_actions in actions.items():
                        if other_actions.get(row) != target:
                            continue
                        value = _cell_value(grid[row][other_source].text, policy=policy)
                        if other_source < target:
                            prefixes.append(value)
                        else:
                            suffixes.append(value)
                    target_value = grid[row][target].text if grid[row][target] else ""
                    merged = self._join_structural_text(
                        prefixes, target_value, suffixes, policy=policy, footnotes=False
                    )
                    if self._numeric_token(merged, policy=policy) is None:
                        invalid_sources.add(source)
                        break
            if not invalid_sources:
                return actions
            actions = {
                source: source_actions
                for source, source_actions in actions.items()
                if source not in invalid_sources
            }
        return {}

    @staticmethod
    def _join_structural_text(
        prefixes: Sequence[str],
        target: str,
        suffixes: Sequence[str],
        *,
        policy: StructuralPolicy = LEGACY,
        footnotes: bool = True,
    ) -> str:
        """A value and its structural markers joined into one token.

        Under EXTENDED a close marker's footnote references follow the token: "(14" with
        ")% (3)" is "(14)% (3)". Without ``footnotes`` (validation) they are left out.
        """
        parts = [part for part in [*prefixes, target, *suffixes] if part]
        if not parts:
            return ""
        if not all(
            _marker_class(part, policy=policy) is not None or part == target for part in parts
        ):
            return " ".join(parts)

        merged = target
        for marker in reversed(prefixes):
            if _marker_class(marker, policy=policy) == "currency":
                merged = f"{marker} {merged}"
            else:
                merged = f"{marker}{merged}"
        references: list[str] = []
        for marker in suffixes:
            if policy is EXTENDED:
                marker, reference = _footnoted_marker(marker)
                if reference:
                    references.append(reference)
            merged = f"{merged} %" if marker == "%" else f"{merged}{marker}"
        if footnotes and references:
            merged = f"{merged} {' '.join(references)}"
        return merged

    @staticmethod
    def _header_cells(
        grid: Sequence[Sequence[Optional[GridCell]]],
        owners: Sequence[int],
        row: int,
    ) -> list[Cell]:
        """The distinct header cells of owning members in one header-zone row, by identity."""

        cells: list[Cell] = []
        for column in owners:
            slot = grid[row][column]
            if slot is None or not visible_text(slot.cell.text):
                continue
            if not any(slot.cell is held for held in cells):
                cells.append(slot.cell)
        return cells

    @staticmethod
    def _independent_header_veto(
        grid: Sequence[Sequence[Optional[GridCell]]],
        header_rows: Sequence[int],
        actions: dict[int, dict[int, int]],
    ) -> dict[int, dict[int, int]]:
        """Keep a marker column whose header cell covers no surviving column (R3.6).

        Mirrors prepare_table's veto: a marker column carrying independent header text
        must remain visible. Callers revalidate the remaining actions.
        """

        surviving = [column for column in range(len(grid[0]) if grid else 0) if column not in actions]
        kept: dict[int, dict[int, int]] = {}
        for source, moves in actions.items():
            independent = False
            for row in header_rows:
                slot = grid[row][source]
                if slot is None or not visible_text(slot.cell.text):
                    continue
                if not any(
                    grid[row][column] is not None and grid[row][column].cell is slot.cell
                    for column in surviving
                ):
                    independent = True
                    break
            if not independent:
                kept[source] = moves
        return kept

    def _structural_columns(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        *,
        policy: StructuralPolicy,
    ) -> list[OutputColumn]:
        """Remove proven marker columns, routing body markers only (R3.5, R3.6).

        Header text never moves: each surviving column owns only itself, and a removed
        column becomes a marker member of the columns it fed.
        """

        actions = self._safe_structural_actions(grid, policy=policy)
        actions = self._independent_header_veto(grid, header_rows, actions)
        actions = self._validated_structural_actions(grid, actions, policy=policy)
        header = set(header_rows)
        columns: list[OutputColumn] = []
        for target in range(len(grid[0])):
            if target in actions:
                continue
            markers = sorted(
                source for source, moves in actions.items() if target in moves.values()
            )
            slots: list[BodySlot] = []
            for row_index, row in enumerate(grid):
                if row_index in header:
                    slots.append(BodySlot())
                    continue
                original = row[target]
                original_text = original.text.strip() if original is not None else ""
                cells: list[Cell] = [original.cell] if original_text else []
                if not markers:  # nothing routes into this column: its own text
                    slots.append(BodySlot(original_text, tuple(cells)))
                    continue
                prefixes: list[str] = []
                suffixes: list[str] = []
                for source in markers:
                    if actions[source].get(row_index) != target:
                        continue
                    source_slot = row[source]
                    value = _cell_value(source_slot.text, policy=policy)
                    (prefixes if source < target else suffixes).append(value)
                    cells.append(source_slot.cell)
                text = self._join_structural_text(
                    prefixes, original_text, suffixes, policy=policy
                )
                slots.append(BodySlot(text, tuple(cells)))
            columns.append(OutputColumn([target], markers, slots))
        return columns

    def _merge_allowed(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        group: OutputColumn,
        column: OutputColumn,
        *,
        policy: StructuralPolicy,
        by_width: bool = False,
    ) -> bool:
        """R2: may column merge into the group on its left? by_width adds the width exception."""

        header = set(header_rows)
        body_rows = [row for row in range(len(grid)) if row not in header]
        label_column = self._label_column(grid, policy=policy)
        if not all(
            self._should_merge_cells(
                GridCell(Cell(group.slots[row].text)),
                GridCell(Cell(column.slots[row].text)),
                policy=policy,
                label=self._holds_label_cell(grid, label_column, group.slots[row], row),
            )
            for row in body_rows
        ):
            return False
        if all(
            _contains_cells(
                self._header_cells(grid, group.owners, row),
                self._header_cells(grid, column.owners, row),
            )
            for row in header_rows
        ):
            return True
        if self._marker_exception(grid, header_rows, body_rows, group, column, policy=policy):
            return True
        return by_width and self._figures_reach_heading(
            grid, header_rows, body_rows, group, column
        )

    @staticmethod
    def _covered(row: Sequence[Optional[GridCell]], cell: Cell) -> list[int]:
        """The source columns a cell covers in one row, by identity."""

        return [
            index for index, slot in enumerate(row) if slot is not None and slot.cell is cell
        ]

    def _figures_reach_heading(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        body_rows: Sequence[int],
        group: OutputColumn,
        column: OutputColumn,
    ) -> bool:
        """R2's width exception: the group's figures stand under the column's heading.

        A filing may start a heading in a later source column than its figure ("0.75 – 0.83"
        in columns 4 to 6 under "2025" in column 6). The group must hold amounts and nothing
        else (_AMOUNT: a lone "1" may be the number of a note, and so may a raised or linked
        number), each in a cell of the same place and width that ends where the heading ends:
        a figure in another cell may have a column of its own. The column must have every
        heading the group has and no text of its own: a rate on a line of its own is no amount
        of the year whose amounts stand in the next lines. For the same reason a heading the
        group gains must not head any other text, unless a lower heading already spans both.
        A group holding R0's label column never qualifies.
        """

        if self._label_column(grid, policy=EXTENDED) in group.owners:
            return False
        reaching = False
        spans: set[tuple[int, int]] = set()
        for row in body_rows:
            mine = group.slots[row]
            if column.slots[row].text:
                return False
            if not mine.text:
                continue
            in_place = sorted(mine.cells, key=lambda cell: self._places[id(cell)])
            pieces = [_text_on_the_line(cell) for cell in in_place]
            if not all(pieces):
                return False
            on_the_line = "".join(pieces)
            reached = [
                cell for cell in mine.cells if column.owners[0] in self._covered(grid[row], cell)
            ]
            if not reached:
                return False
            spans.add(self._places[id(reached[0])])
            text = visible_text(mine.text)
            # "(<a>1.2</a>)" is an amount only through its link; its brackets prove nothing. Only
            # a note behind the whole amount may be raised or linked.
            if _is_amount(text) != _is_amount(on_the_line) or not "".join(text.split()).startswith(
                "".join(on_the_line.split())
            ):
                return False
            if _is_amount(text):
                reaching = True
            elif not all(
                is_complete_number(value) or is_nil_value(value) or is_currency_marker(value)
                for value in (text, on_the_line)
            ):
                return False
        if not reaching or len(spans) > 1:
            return False
        lowest = next(
            filter(
                None,
                (self._header_cells(grid, column.owners, row) for row in reversed(header_rows)),
            ),
            [],
        )
        if {self._places[id(cell)][1] for cell in lowest} != {end for _, end in spans}:
            return False

        shared = False  # whether a heading below the current header row spans just these two
        for row in reversed(header_rows):
            left = self._header_cells(grid, group.owners, row)
            right = self._header_cells(grid, column.owners, row)
            if not _contains_cells(right, left):
                return False
            gained = [cell for cell in right if not _contains_cells(left, [cell])]
            if not shared and any(
                self._heads_other_text(grid, body_rows, cell, group, column) for cell in gained
            ):
                return False
            shared = shared or any(
                _contains_cells(left, [cell])
                and not self._heads_other_text(grid, body_rows, cell, group, column)
                for cell in right
            )
        return True

    def _heads_other_text(
        self,
        grid: List[List[Optional[GridCell]]],
        body_rows: Sequence[int],
        heading: Cell,
        group: OutputColumn,
        column: OutputColumn,
    ) -> bool:
        """Whether a heading covers a body cell outside the group and the column, in any row."""

        taken = {*group.owners, *group.markers, *column.owners, *column.markers}
        covered = {
            index
            for row in range(len(grid))
            for index in self._covered(grid[row], heading)
            if index not in taken
        }
        return any(
            grid[row][index] is not None and grid[row][index].cell.text.strip()
            for row in body_rows
            for index in covered
        )

    def _belongs_to_the_right(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        group: OutputColumn,
        column: OutputColumn,
        following: Sequence[OutputColumn],
        *,
        policy: StructuralPolicy,
    ) -> bool:
        """Whether merging column into the group would cut a label off from its figures.

        A label above the first figures that reaches over the next columns ("US$ (1)" over the
        column its figures start in) belongs with them when they all merge with its column. It is
        cut off when they no longer merge once the column has joined the group. A column
        that holds the end of the group's own value (a "%", or the number behind a currency
        mark) still joins it, and so does anything beside R0's label column.
        """

        header = set(header_rows)
        body_rows = [row for row in range(len(grid)) if row not in header]
        if self._label_column(grid, policy=policy) in group.owners:
            return False
        for row in body_rows:
            mine, theirs = group.slots[row].text, column.slots[row].text
            if mine and theirs and (
                _marker_class(theirs, policy=policy) is not None
                or self.is_footnote(theirs)
                or self._numeric_token(f"{mine} {theirs}", policy=policy) is not None
            ):
                return False
        for row in self._label_rows(grid, body_rows, policy=policy):
            for cell in column.slots[row].cells:
                if not visible_text(cell.text)[:1].isalpha():
                    continue
                last = self._covered(grid[row], cell)[-1]
                reached = [other for other in following if other.owners[0] <= last]
                if reached and self._merges_through(
                    grid, header_rows, column, reached, policy=policy
                ) and not self._merges_through(
                    grid, header_rows, self._merged_column(group, column), reached, policy=policy
                ):
                    return True
        return False

    def _label_rows(
        self,
        grid: List[List[Optional[GridCell]]],
        body_rows: Sequence[int],
        *,
        policy: StructuralPolicy,
    ) -> list[int]:
        """The body rows above the first figure outside R0's label column."""

        label_column = self._label_column(grid, policy=policy)
        rows: list[int] = []
        for row in body_rows:
            for index, slot in enumerate(grid[row]):
                if slot is None or index == label_column or not slot.text.strip():
                    continue
                if self._may_be_figure(slot.cell, policy=policy):
                    return rows
            rows.append(row)
        return rows

    def _is_figure(self, text: str, *, policy: StructuralPolicy) -> bool:
        """Whether a text is a figure or its beginning, or holds an amount ("USD 1,000 (a)")."""

        return (
            text[:1].isdigit()
            or self._is_numeric_fragment(text, policy=policy)
            or is_complete_number(text)
            or bool(_NO_LABEL_NUMBER.search(text))
        )

    def _may_be_figure(self, cell: Cell, *, policy: StructuralPolicy) -> bool:
        """Whether a cell reads as a figure, raised type included; "US$" with a note does not."""

        return self._is_figure(
            visible_text(cell.text), policy=policy
        ) and not is_currency_marker(_text_on_the_line(cell))

    def _holds_figures(
        self, column: OutputColumn, rows: Sequence[int], *, policy: StructuralPolicy
    ) -> bool:
        """Whether a column holds a figure on the line, and not only note marks, in some row."""

        return any(
            self._is_figure(_text_on_the_line(cell), policy=policy)
            for row in rows
            for cell in column.slots[row].cells
        )

    def _merges_through(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        group: OutputColumn,
        columns: Sequence[OutputColumn],
        *,
        policy: StructuralPolicy,
    ) -> bool:
        """Whether the columns merge into the group one after the other."""

        for column in columns:
            if not self._merge_allowed(
                grid, header_rows, group, column, policy=policy, by_width=True
            ):
                return False
            group = self._merged_column(group, column)
        return True

    def _marker_exception(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        body_rows: Sequence[int],
        group: OutputColumn,
        column: OutputColumn,
        *,
        policy: StructuralPolicy,
    ) -> bool:
        """R2's marker exception: a headerless group of currency markers.

        Every non-empty body slot of the group must be a currency marker, with at least
        one, and the column must hold a value that validates when joined in each of those
        rows. An empty group never qualifies. "(" columns are left to the careful merge,
        because _should_merge_cells can never pass for them. In R0's label column only "$"
        is a currency marker (R4, revision 17).
        """

        if any(self._header_cells(grid, group.owners, row) for row in header_rows):
            return False
        marker_rows = [row for row in body_rows if group.slots[row].text]
        if not marker_rows:
            return False
        label_column = self._label_column(grid, policy=policy)
        for row in marker_rows:
            marker = _cell_value(group.slots[row].text, policy=policy)
            label = self._holds_label_cell(grid, label_column, group.slots[row], row)
            if _marker_class(marker, policy=policy, label=label) != "currency":
                return False
            value = column.slots[row].text.strip()
            joined = self._join_structural_text([marker], value, [], policy=policy)
            if not value or self._numeric_token(joined, policy=policy) is None:
                return False
        return True

    @staticmethod
    def _merged_column(group: OutputColumn, column: OutputColumn) -> OutputColumn:
        """R1: combine every body row; a source cell already in the group counts once."""

        slots: list[BodySlot] = []
        for mine, theirs in zip(group.slots, column.slots):
            if not theirs.text:
                slots.append(mine)
            elif not mine.text:
                slots.append(theirs)
            elif theirs.cells and _contains_cells(mine.cells, theirs.cells):
                slots.append(mine)
            else:
                added = tuple(cell for cell in theirs.cells if not _contains_cells(mine.cells, [cell]))
                slots.append(BodySlot(f"{mine.text} {theirs.text}", mine.cells + added))
        return OutputColumn(
            group.owners + column.owners, group.markers + column.markers, slots
        )

    def _merge_grid(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        *,
        policy: StructuralPolicy,
    ) -> list[OutputColumn]:
        """The careful marker merge, then the left-to-right legacy merge under R1 and R2.

        The merge by where cells stand over each other counts only when it is proved for the
        whole table (_proved_by_place). Otherwise the table is laid out without it.
        """

        if not grid or not grid[0]:
            return []
        columns = self._structural_columns(grid, header_rows, policy=policy)
        plain = self._merge_columns(grid, header_rows, columns, policy=policy)
        by_width = self._merge_columns(grid, header_rows, columns, policy=policy, by_width=True)
        if self._proved_by_place(grid, header_rows, plain, by_width, policy=policy):
            return by_width
        return plain

    def _merge_columns(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        columns: Sequence[OutputColumn],
        *,
        policy: StructuralPolicy,
        by_width: bool = False,
    ) -> list[OutputColumn]:
        """Merge the columns from left to right, with or without the rules on width."""

        merged: list[OutputColumn] = []
        for index, column in enumerate(columns):
            if (
                merged
                and self._merge_allowed(
                    grid, header_rows, merged[-1], column, policy=policy, by_width=by_width
                )
                and not (
                    by_width
                    and self._belongs_to_the_right(
                        grid, header_rows, merged[-1], column, columns[index + 1 :], policy=policy
                    )
                )
            ):
                merged[-1] = self._merged_column(merged[-1], column)
            else:
                merged.append(column)
        return merged

    def _proved_by_place(
        self,
        grid: List[List[Optional[GridCell]]],
        header_rows: Sequence[int],
        plain: Sequence[OutputColumn],
        by_width: Sequence[OutputColumn],
        *,
        policy: StructuralPolicy,
    ) -> bool:
        """Whether the merge by width only puts figures under the headings they stand under.

        Checked for every body cell against the plain merge, in rows of labels too. A heading
        it gains must stand over it and be no amount (a row of figures taken for a heading).
        A heading it loses must not stand over it, and must give way to another that does: a
        heading of the header rows, or a label of a proved row of labels (_heading_labels),
        which never takes the place of a period or of the only heading. The texts of a slot
        stay together, and only a proved row of labels splits a column that held text. A
        column whose figures gain a heading must be filled in the same rows as the other
        columns (_filled_alike).
        """

        if [column.owners for column in plain] == [column.owners for column in by_width]:
            return True
        header = set(header_rows)
        body_rows = [row for row in range(len(grid)) if row not in header]
        labels = self._heading_labels(grid, body_rows, by_width, policy=policy)

        def headings(column: OutputColumn) -> list[Cell]:
            return [
                cell for row in header_rows for cell in self._header_cells(grid, column.owners, row)
            ]

        above = [headings(column) for column in by_width]
        # Of two equal headings over a column one is written (_split_headers), and "~~2025~~"
        # counts as equal to "2025": no merged column may hold two such headings.
        kept = [column.owners for column in plain]
        if any(
            cell.text != other.text and _header_key(cell.text) == _header_key(other.text)
            for column, cells in zip(by_width, above)
            if column.owners not in kept
            for at, cell in enumerate(cells)
            for other in cells[at + 1 :]
        ):
            return False
        gaining: set[int] = set()
        place = {
            (row, id(cell)): index
            for index, column in enumerate(by_width)
            for row in body_rows
            for cell in column.slots[row].cells
        }
        for column in plain:
            old = headings(column)
            split: set[int] = set()
            for row in body_rows:
                cells = column.slots[row].cells
                # The labels of one slot may part; the pieces of a figure stay together.
                for part in [(cell,) for cell in cells] if row in labels else [cells]:
                    if not part:
                        continue
                    places = {place.get((row, id(cell))) for cell in part}
                    index = places.pop()
                    if places or index is None:
                        return False
                    new = by_width[index].slots[row].cells
                    if row in labels:
                        if not _contains_cells(cells, new):
                            return False
                    elif not self._same_or_rejoined(part, new):
                        return False
                    else:
                        split.add(index)
                    under = {at for cell in part for at in self._covered(grid[row], cell)}

                    def stands_over(heading: Cell, rows: Sequence[int]) -> bool:
                        return any(under & {*self._covered(grid[r], heading)} for r in rows)

                    gained = [cell for cell in above[index] if not _contains_cells(old, [cell])]
                    lost = [cell for cell in old if not _contains_cells(above[index], [cell])]
                    if any(
                        _is_amount(cell.text) or not stands_over(cell, header_rows)
                        for cell in gained
                    ) or any(stands_over(cell, header_rows) for cell in lost):
                        return False
                    if gained:
                        gaining.add(index)
                    if lost and not gained and row not in labels and (
                        not above[index]
                        or any(is_year_like(cell.text) or is_period_text(cell.text) for cell in lost)
                        or not any(
                            stands_over(cell, [label]) and not _NOTE_NUMBER.fullmatch(cell.text)
                            for label in labels
                            for cell in by_width[index].slots[label].cells
                        )
                    ):
                        return False
            if len(split) > 1 and not any(
                self._labels_differ(grid, [by_width[index] for index in split], row)
                for row in labels
            ):
                return False
        rows = [row for row in body_rows if row not in labels]
        return all(self._filled_alike(grid, rows, by_width, index, policy=policy) for index in gaining)

    def _filled_alike(
        self,
        grid: List[List[Optional[GridCell]]],
        rows: Sequence[int],
        columns: Sequence[OutputColumn],
        index: int,
        *,
        policy: StructuralPolicy,
    ) -> bool:
        """Whether a column is filled in just the rows that fill each other column.

        A figure alone on its line, beside empty columns that other lines fill, is a rate, a
        share, a length of time or the number of a note rather than an amount of its year.
        Without another filled column, or with one line only, nothing tells the two apart.
        """

        label_column = self._label_column(grid, policy=policy)

        def filled(column: OutputColumn) -> list[int]:
            return [row for row in rows if column.slots[row].text]

        others = [
            filled(column)
            for at, column in enumerate(columns)
            if at != index and label_column not in column.owners and filled(column)
        ]
        mine = filled(columns[index])
        return len(mine) > 1 and bool(others) and all(other == mine for other in others)

    def _labels_differ(
        self,
        grid: List[List[Optional[GridCell]]],
        columns: Sequence[OutputColumn],
        row: int,
    ) -> bool:
        """Whether no label of the row stands over two of the columns."""

        over = [self._header_cells(grid, column.owners, row) for column in columns]
        return not any(
            _contains_cells(others, [cell])
            for index, cells in enumerate(over)
            for others in over[index + 1 :]
            for cell in cells
        )

    @staticmethod
    def _same_or_rejoined(cells: Sequence[Cell], slot: Sequence[Cell]) -> bool:
        """Whether a slot holds just these cells, or a currency sign and the figure behind it."""

        if len(slot) == len(cells):
            return True
        texts = [visible_text(cell.text) for cell in slot]
        return (
            len(texts) == 2
            and is_currency_marker(texts[0])
            and (is_complete_number(texts[1]) or is_nil_value(texts[1]))
        )

    def _heading_labels(
        self,
        grid: List[List[Optional[GridCell]]],
        body_rows: Sequence[int],
        columns: Sequence[OutputColumn],
        *,
        policy: StructuralPolicy,
    ) -> list[int]:
        """The body rows that are proved to hold headings: a label over every column of figures.

        The row stands above the first figure, and each column that holds a figure further
        down has a label of its own there. "N/A", a dash, the number of a note or an amount
        is none.
        """

        label_column = self._label_column(grid, policy=policy)
        rows: list[int] = []
        for row in self._label_rows(grid, body_rows, policy=policy):
            over = [
                self._header_cells(grid, column.owners, row)
                for column in columns
                if label_column not in column.owners
                and self._holds_figures(
                    column, [below for below in body_rows if below > row], policy=policy
                )
            ]
            if any(self._may_be_figure(cell, policy=policy) for cells in over for cell in cells):
                continue
            texts = [" ".join(visible_text(cell.text) for cell in cells) for cells in over]
            if len(texts) > 1 and all(
                text == "%"
                or (any(map(str.isalpha, text)) and not _NO_LABEL.fullmatch(text))
                for text in texts
            ):
                rows.append(row)
        return rows

    def column_header_cells(self, index: int) -> list[list[Cell]]:
        """Per header-zone row, the distinct header cells of an output column's owners."""

        owners = self.columns[index].owners
        return [self._header_cells(self.source_grid, owners, row) for row in self.roles.header_rows]

    def _output_grid(self) -> List[List[GridCell]]:
        """One row per source row: header rows hold each column's header-cell text, body
        rows its merged body text."""

        header = set(self.roles.header_rows)
        rows: List[List[GridCell]] = []
        for row_index in range(len(self.source_grid)):
            if row_index in header:
                texts = [
                    " ".join(
                        cell.text
                        for cell in self._header_cells(self.source_grid, column.owners, row_index)
                    )
                    for column in self.columns
                ]
            else:
                texts = [column.slots[row_index].text for column in self.columns]
            rows.append([GridCell(Cell(text=text)) for text in texts])
        return rows

    def to_matrix(self) -> List[List[str]]:
        """Convert grid to text matrix"""
        return [[cell.text if cell else "" for cell in row] for row in self.grid]

    def _normalize_text(self, text: str) -> str:
        """Normalize text while preserving deliberate blanks"""
        if text is None:
            return ""
        return str(text).replace("\xa0", " ").strip()

    def _process_headers(self, matrix: List[List[str]]) -> tuple[List[str], List[List[str]]]:
        """Fuse the R0 header zone into one header line per output column (R5, R6).

        Each header-zone row contributes its text, top to bottom, joined with " — ";
        empty texts and a text equal to the one kept before it are skipped. Equality
        compares link destinations too, so equal labels with different links are both
        kept. A header cell is written at most once per column: a cell already met in an
        earlier row of the column (a rowspan, or a span that overlapping markup interrupts)
        is left out, so the line stays within R6a's header_capacity. With an empty header
        zone the header cells are empty and every row is body.

        Returns:
            Tuple of (headers, data_rows)
        """
        if not matrix:
            return [], []

        header_rows = [row for row in self.roles.header_rows if row < len(matrix)]
        ncols = len(matrix[0])
        headers = []
        for column in range(ncols):
            parts: list[str] = []
            previous = None
            met: list[Cell] = []
            for row in header_rows:
                text = self._normalize_text(matrix[row][column]) if column < len(matrix[row]) else ""
                if column < len(self.columns):
                    cells = self._header_cells(self.source_grid, self.columns[column].owners, row)
                    new = [cell for cell in cells if not any(cell is held for held in met)]
                    met.extend(new)
                    if len(new) < len(cells):
                        text = self._normalize_text(" ".join(cell.text for cell in new))
                key = _header_key(text)
                if not key[0] or key == previous:
                    continue
                parts.append(text)
                previous = key
            headers.append(" — ".join(parts))
        header = set(header_rows)
        data = [row for index, row in enumerate(matrix) if index not in header]
        return headers, data

    def _kept_columns(self, headers: List[str], data: List[List[str]]) -> List[int]:
        """Columns holding header text or body text (R7)."""

        return [
            column
            for column in range(len(headers))
            if self._normalize_text(headers[column])
            or any(column < len(row) and self._normalize_text(row[column]) for row in data)
        ]

    def _clean_empty_rows_and_cols(self, headers: List[str], data: List[List[str]]) -> tuple[List[str], List[List[str]]]:
        """Remove empty rows, and columns with neither header text nor body text (R7)."""

        cleaned_data = [row for row in data if any(self._normalize_text(cell) for cell in row)]
        keep = self._kept_columns(headers, cleaned_data)
        if not keep:
            return [], []
        new_headers = [headers[column] for column in keep]
        new_data = [[row[column] if column < len(row) else "" for column in keep] for row in cleaned_data]
        return new_headers, new_data

    def _inside_zone_cell(self, cell: Cell, zone_nodes: set[int]) -> bool:
        """Whether a cell's node lies inside another header-zone cell's node (a nested table)."""

        parent = cell.node.parent if cell.node is not None else None
        while parent is not None and parent is not self.table_element:
            if id(parent) in zone_nodes:
                return True
            parent = parent.parent
        return False

    def _header_record(self, header_line: str | None, kept: Sequence[int]) -> TableHeaderRecord:
        """R6a's inputs for the header line this render wrote; each source cell counts once.

        A table nested inside a cell has its cells read for the outer row that holds it and
        again for its own rows, and that cell's text already holds them, so a zone cell
        inside another zone cell is left out. A table that lxml keeps in the ``<tr>`` itself,
        directly or in a wrapper such as ``<div>``, is read once, in that row (revision 18);
        any node still read twice counts at its first read in document order. Both rules
        apply to header_source and header_capacity alike.
        """

        zone_cells: list[Cell] = []
        for row in self.roles.header_rows:
            for slot in self.source_grid[row]:
                if slot is not None and not any(slot.cell is held for held in zone_cells):
                    zone_cells.append(slot.cell)
        document_order = {id(cell): index for index, cell in enumerate(
            cell for row in self.cells for cell in row
        )}
        zone_cells.sort(key=lambda cell: document_order[id(cell)])
        zone_nodes = {id(cell.node) for cell in zone_cells if cell.node is not None}
        zone_cells = [cell for cell in zone_cells if not self._inside_zone_cell(cell, zone_nodes)]
        first_reads: dict[int, Cell] = {}
        for cell in zone_cells:
            first_reads.setdefault(id(cell.node) if cell.node is not None else id(cell), cell)
        zone_cells = list(first_reads.values())
        texts = [
            inline_text(cell.node) if cell.node is not None else cell.text
            for cell in zone_cells
        ]
        split_texts = [
            cell.node.get_text(" ", strip=True) if cell.node is not None else cell.text
            for cell in zone_cells
        ]
        # Both readings, as strict's source pool holds them (quality.trace_numeric_failures).
        source = Counter(_normalized_numbers(" ".join(text for text in split_texts if text))) | Counter(
            _normalized_numbers(" ".join(text for text in texts if text))
        )
        covering = [
            [cell for cells in self.column_header_cells(index) for cell in cells] for index in kept
        ]
        columns = [
            sum(1 for cells in covering if any(cell is held for held in cells)) for cell in zone_cells
        ]
        capacity: Counter[str] = Counter()
        for text, heads in zip(texts, columns):
            for token, count in Counter(_normalized_numbers(text)).items():
                capacity[token] += count * heads
        return TableHeaderRecord(
            header_line,
            tuple(sorted(source.items())),
            tuple(sorted((token, count) for token, count in capacity.items() if count)),
            tuple((text, heads) for text, heads in zip(texts, columns) if text),
        )

    def _looks_like_list_table(self) -> bool:
        """Special case - some quirky files format lists as tables.

        A table that folds a table nested in a row outside every cell into that row is never
        one: it had more rows before revision 18, and a list line keeps only the row's last
        cell.
        """
        if len(self.cells) != 1 or self._folds_a_table_outside_cells:
            return False
        row = self.cells[0]
        texts = [c.text.strip() for c in row]
        has_bullet = any(t in BULLETS for t in texts)
        has_payload = any(t for t in texts[1:])
        return has_bullet and has_payload

    def to_markdown(self) -> str:
        """
        Convert table to markdown format.

        Returns:
            Markdown table string
        """
        self.header_record = None
        # Special-case list tables
        if self._looks_like_list_table():
            row = self.cells[0]
            payload = ""
            for c in reversed(row):
                t = c.text.strip()
                if t and t not in BULLETS:
                    payload = t
                    break
            return f"- {payload}" if payload else ""

        # Get the matrix
        matrix = self.to_matrix()
        if not matrix:
            return ""

        # Process headers
        headers, data = self._process_headers(matrix)
        kept = self._kept_columns(headers, data)

        # Clean empty rows/columns
        headers, data = self._clean_empty_rows_and_cols(headers, data)

        if not headers and not data:
            return ""

        # Build markdown table
        lines = []

        # Header row
        header_line = None
        if headers:
            escaped_headers = [_escape_table_pipes(str(h)) for h in headers]
            lines.append("| " + " | ".join(escaped_headers) + " |")
            lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
            if any(self._normalize_text(h) for h in headers):
                header_line = lines[0]

        # Data rows
        for row in data:
            # Pad row to match header length
            while len(row) < len(headers):
                row.append("")
            # Escape pipe characters
            escaped_row = [_escape_table_pipes(str(cell)) for cell in row[:len(headers)]]
            lines.append("| " + " | ".join(escaped_row) + " |")

        self.header_record = self._header_record(header_line, kept)
        return "\n".join(lines)

    def md(self) -> str:
        """Alias for to_markdown() for backwards compatibility"""
        return self.to_markdown()
