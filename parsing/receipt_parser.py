"""Main receipt HTML parser.

A note on ``total_price`` (IMPORTANT — a downstream ledger reads this field):

``total_price`` is the amount actually **charged**, i.e. net of all discounts.
That has always been its documented meaning, but until per-line discounts were
parsed it silently equalled the gross total on every non-German receipt,
because the discount detection was German-text-based ("Preisvorteil",
"Rabatt", "zu zahlen") and matched nothing on e.g. Bulgarian receipts.  Every
couponed trip was therefore overstated.

The fields now are:

``total_price``           what the card was charged  (gross - discounts)
``total_price_gross``     sum of the printed line totals, before discounts
``total_price_no_saving`` unchanged alias of ``total_price_gross`` (compat)
``discount_total``        every discount on the receipt
``lidlplus_saved_amount`` the Lidl Plus coupon share of that
``sticker_discount_amount`` the in-store markdown share of that
``total_price_source``    provenance of ``total_price``, for auditing

Consumers that want the pre-discount figure must read ``total_price_gross``
(or ``total_price_no_saving``) explicitly.
"""

import re
from typing import Dict, Any, List, Optional, Tuple
from bs4 import BeautifulSoup, Tag

from .info_extractor import extract_basic_receipt_info_from_html
from .items_extractor import extract_items_and_spans, find_purchase_list
from .money import to_float, to_str


def _extract_charged_total(soup: BeautifulSoup) -> Tuple[Optional[float], Optional[str]]:
    """Read the authoritative charged total from the receipt summary.

    Lidl stamps the machine-readable ``data-receipt-total`` attribute (dotted
    decimal, e.g. "51.77") on the summary total spans.  When present it beats
    any arithmetic we could do ourselves.
    """
    for span in soup.find_all(attrs={"data-receipt-total": True}):
        value = to_float(span.get("data-receipt-total"))
        if value:
            return value, "data-receipt-total"
    return None, None


def _explicit_pfand(purchase_text: str) -> List[float]:
    """The amounts of the "Pfandrückgabe -1,50" lines in this text."""
    amounts = re.findall(r"Pfandrückgabe\s*(-?\d+,\d+)", purchase_text)
    return [abs(to_float(amount, 0.0)) for amount in amounts]


def _calculated_pfand(purchase_text: str) -> List[float]:
    """The amounts of the calculations with a *negative* quantity in this text.

    Deposit returns appear as e.g. "-3 x 0,25".  Positive-quantity spans
    (regular items, kg weights like "0,248 x 3,55") must not match.
    """
    calculations = re.findall(r"(-\d+)\s*x\s*(\d+,\d+)", purchase_text)
    return [
        round(abs(to_float(qty, 0.0) * to_float(price, 0.0)), 2)
        for qty, price in calculations
    ]


def _pfand_outside_items(
    soup: BeautifulSoup, receipt_data: Dict[str, Any], item_spans: List[Tag]
) -> float:
    """Record deposit returns in ``saved_pfand``; return the part gross lacks.

    The gross total holds the lines that became items (``item_spans``), so
    only deposit returns printed elsewhere may still be subtracted.  That
    includes an article line too incomplete to become an item.
    """
    purchase_list = soup.find("span", class_="purchase_list")
    if not purchase_list:
        return 0.0
    # Compared by identity: tags with the same content are equal
    counted = {id(span) for span in item_spans}
    outside_text = "".join(
        # The separator keeps the texts around an item apart
        "|" if any(id(parent) in counted for parent in text.parents) else text
        for text in purchase_list.strings
    )
    purchase_text = purchase_list.get_text()

    # Calculations count only when no return is printed with its amount.
    explicit = _explicit_pfand(purchase_text)
    pfand_savings = sum(explicit or _calculated_pfand(purchase_text))
    if pfand_savings <= 0:
        return 0.0
    receipt_data["saved_pfand"] = to_str(pfand_savings)
    if explicit:
        return round(sum(_explicit_pfand(outside_text)), 2)

    # A calculation may also be printed beside the item that it explains.
    returned = [
        -(to_float(item.get("line_total"), 0.0) or 0.0)
        for item in receipt_data["items"]
    ]
    missing = 0.0
    for amount in _calculated_pfand(outside_text):
        if amount in returned:
            returned.remove(amount)
        else:
            missing += amount
    return round(missing, 2)


def _apply_structural_discounts(
    receipt_data: Dict[str, Any], gross: float
) -> float:
    """Populate the discount fields from the per-item discounts.

    Returns the total discount amount.
    """
    coupon_total = 0.0
    markdown_total = 0.0
    other_total = 0.0
    sticker_pcts = []

    for item in receipt_data["items"]:
        for discount in item.get("discounts") or []:
            amount = to_float(discount.get("amount"), 0.0) or 0.0
            kind = discount.get("type")
            if kind == "lidlplus_coupon":
                coupon_total += amount
            elif kind == "markdown":
                markdown_total += amount
                if discount.get("percent") is not None:
                    sticker_pcts.append(discount["percent"])
            else:
                other_total += amount

    discount_total = coupon_total + markdown_total + other_total

    receipt_data["discount_total"] = to_str(discount_total) if discount_total else None
    receipt_data["lidlplus_saved_amount"] = to_str(coupon_total) if coupon_total else None
    # A float, as the text-based extraction has always stored it.
    receipt_data["sticker_discount_amount"] = (
        round(markdown_total, 2) if markdown_total else None
    )
    receipt_data["sticker_discount_pct"] = sticker_pcts
    # "saved_amount" has always meant the non-Lidl-Plus savings.
    regular = markdown_total + other_total
    receipt_data["saved_amount"] = to_str(regular) if regular else None

    return discount_total


def _apply_legacy_savings(
    soup: BeautifulSoup, receipt_data: Dict[str, Any], pfand_outside_items: float
) -> float:
    """Sum the savings found by the German text-based extraction.

    Used only when the purchase list carries no ``span.discount`` markup.
    ``saved_amount`` already includes the RABATT sticker amounts, so
    ``sticker_discount_amount`` (their breakdown) is not added again.
    """
    total_savings = 0.0

    for field in ("saved_amount", "lidlplus_saved_amount"):
        value = to_float(receipt_data.get(field))
        if value:
            total_savings += value

    return total_savings + pfand_outside_items


def parse_receipt_html(
    html_content: str,
    receipt_id: str,
    receipt_date: str,
    total_amount: float,
    store: str,
    purchase_time: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Parse receipt HTML content to extract items, discounts and totals.

    Args:
        html_content: HTML content of the receipt (from ticket.htmlPrintedReceipt)
        receipt_id: Receipt ID
        receipt_date: Receipt date
        total_amount: Total amount from API (0 on e.g. Bulgarian receipts,
            where the HTML is the only source)
        store: Store name
        purchase_time: Time of purchase as "HH:MM", if known

    Returns:
        dict: Parsed receipt data
    """
    soup = BeautifulSoup(html_content, "html.parser")

    receipt_data = extract_basic_receipt_info_from_html(
        soup, receipt_id, receipt_date, store, purchase_time
    )
    receipt_data["items"], item_spans = extract_items_and_spans(soup)

    # Gross total = the sum of the *printed* line totals.  Recomputing from
    # quantity * unit_price drifts on weighed items (see items_extractor).
    gross = 0.0
    for item in receipt_data["items"]:
        line_total = to_float(item.get("line_total"))
        if line_total is None:
            qty = to_float(item.get("quantity"), 1.0) or 1.0
            price = to_float(item.get("price"), 0.0) or 0.0
            line_total = qty * price
            # Returns (e.g. "RETOURE Sodaw." -14,00 x -1) have a negative
            # price and a negative quantity, but must lower the total
            if qty < 0 or price < 0:
                line_total = -abs(line_total)
        gross += line_total
    gross = round(gross, 2)

    if gross > 0:
        receipt_data["total_price_gross"] = to_str(gross)
        # Kept as an alias so existing consumers keep working.
        receipt_data["total_price_no_saving"] = to_str(gross)

    # Prefer the structural per-line discounts; fall back to the legacy
    # German text heuristics only when the purchase list has no discount markup.
    has_discount_markup = bool(
        find_purchase_list(soup).find("span", class_="discount")
    )
    pfand_extra = _pfand_outside_items(soup, receipt_data, item_spans)
    if has_discount_markup:
        total_savings = _apply_structural_discounts(receipt_data, gross) + pfand_extra
    else:
        total_savings = _apply_legacy_savings(soup, receipt_data, pfand_extra)

    # Establish what was actually charged, most trustworthy source first:
    # the machine-readable total, then the API's totalAmount, then the
    # printed "zu zahlen", and only then our own arithmetic.
    charged, source = _extract_charged_total(soup)
    if charged is None:
        api_total = to_float(total_amount, 0.0)
        if api_total:
            charged, source = api_total, "api-total-amount"
    if charged is None and receipt_data.get("total_price"):
        # info_extractor's German "zu zahlen" line.
        charged, source = to_float(receipt_data["total_price"]), "zu-zahlen"
    if charged is None and gross > 0:
        computed = round(gross - total_savings, 2)
        if computed > 0:
            charged, source = computed, "gross-minus-discounts"

    if charged is not None:
        receipt_data["total_price"] = to_str(charged)
        receipt_data["total_price_source"] = source

        # Cross-check: the parsed discounts should reconcile gross to charged.
        if gross > 0 and abs((gross - total_savings) - charged) > 0.02:
            print(
                f"  Warnung: Bon {receipt_id}: Brutto {to_str(gross)} - Rabatte "
                f"{to_str(total_savings)} = {to_str(round(gross - total_savings, 2))} "
                f"weicht vom belasteten Betrag {to_str(charged)} ab"
            )

    return receipt_data
