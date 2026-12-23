"""Tests for the printed line total of an item (parsing/items_extractor.py)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from bs4 import BeautifulSoup

from parsing.items_extractor import extract_receipt_items_from_html


def span(art_id, name, unit_price, text, quantity="1", line=None, bold=False):
    """One article span; ``line`` is the printed line it belongs to, if known."""
    line_id = f' id="purchase_list_line_{line}"' if line else ""
    return (
        f'<span class="article{" css_bold" if bold else ""}"{line_id}'
        f' data-art-id="{art_id}" data-art-description="{name}"'
        f' data-art-quantity="{quantity}" data-unit-price="{unit_price}">{text}</span>'
    )


def purchase_list(*spans):
    return f'<span class="purchase_list">{"".join(spans)}</span>'


def items_of(*spans):
    return extract_receipt_items_from_html(
        BeautifulSoup(purchase_list(*spans), "html.parser")
    )


@pytest.mark.parametrize("line", [1, None], ids=["line id", "no line id"])
def test_price_like_name_is_not_the_line_total(line):
    items = items_of(
        span("1", "Cola 1,25 L", "0,99", "Cola 1,25 L", line=line),
        span("1", "Cola 1,25 L", "0,99", "    0,99 A", line=line),
    )
    assert [i["line_total"] for i in items] == ["0,99"]


def test_calculation_like_name_does_not_hide_the_line_total():
    # Differs from quantity x unit price, so a recomputed total would show
    items = items_of(
        span("1", "Saft 0,2 x 10", "1,99", "Saft  0,2 x 10     1,89 A", line=1)
    )
    assert items[0]["line_total"] == "1,89"


def test_unit_price_is_not_the_line_total_in_the_bold_layout():
    # The second item lacks its bold total: recompute, do not take the unit price
    items = items_of(
        span("1", "Brot", "2,00", "Brot", line=1),
        span("1", "Brot", "2,00", "2,00", line=1, bold=True),
        span("2", "Zitronen", "1,99", "Zitronen", "0,3", line=2),
        span("2", "Zitronen", "1,99", "EUR/kg 1,99", "0,3", line=2),
    )
    assert [i["line_total"] for i in items] == ["2,00", "0,60"]


def test_bold_total_may_carry_the_tax_letter():
    items = items_of(
        span("1", "Zitronen", "1,99", "Zitronen", "0,3", line=1),
        span("1", "Zitronen", "1,99", "   0,59 A", "0,3", line=1, bold=True),
    )
    assert items[0]["line_total"] == "0,59"


def test_trailing_total_counts_beside_an_article_with_a_bold_total():
    items = items_of(
        span("1", "Zitronen", "1,99", "Zitronen   0,59 A", "0,3", line=1),
        span("2", "Brot", "2,00", "Brot", line=2),
        span("2", "Brot", "2,00", "2,00", line=2, bold=True),
    )
    assert [i["line_total"] for i in items] == ["0,59", "2,00"]


@pytest.mark.parametrize("text", ["EUR/kg 1,99   0,59 A", "0,300 kg x 1,99 EUR/kg   0,59 A"])
def test_total_printed_after_a_unit_price_is_the_line_total(text):
    items = items_of(span("1", "Zitronen", "1,99", text, "0,3", line=1))
    assert items[0]["line_total"] == "0,59"


def test_total_printed_after_a_calculation_is_the_line_total():
    # No quantity attribute, so a recomputed total would be 0,25
    name = "Pfandrückgabe"
    html = (
        '<span class="article" id="purchase_list_line_1" data-art-id="1"'
        f' data-art-description="{name}" data-unit-price="0,25">'
        f"{name} -3 x 0,25   -0,75</span>"
    )
    assert [i["line_total"] for i in items_of(html)] == ["-0,75"]


def test_adjacent_calculations_with_totals_are_separate_items():
    name = "Pfandrückgabe"
    items = items_of(
        span("1", name, "0,25", f"{name} -3 x 0,25   -0,75", "-3"),
        span("1", name, "0,25", f"{name} -2 x 0,25   -0,50", "-2"),
    )
    assert [i["line_total"] for i in items] == ["-0,75", "-0,50"]
