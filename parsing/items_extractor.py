"""Extract receipt items — and the discounts attached to them — from HTML."""

import re
from itertools import groupby
from typing import List, Dict, Any, Optional, Tuple
from bs4 import BeautifulSoup, Tag

from .discount_extractor import parse_discount_group, split_discount_spans
from .money import to_float, to_str

# A bare price on its own span, e.g. "12,77" or "12,77 A" (German layout puts
# the line total in a dedicated css_bold span).
_BARE_PRICE_RE = re.compile(r"^(-?\d+[,.]\d{2})\s*[A-ZА-Я]?$")
# A "quantity x unit price" calculation, e.g. "4,000 x 1,32", or a deposit
# return "-3 x 0,25".  Its numbers are never line totals.
_CALCULATION_RE = re.compile(r"-?\d+(?:[,.]\d+)?\s*[xX]\s*-?\d+(?:[,.]\d+)?")
# A unit price alone on its span, e.g. "EUR/kg 1,99".  Never a line total, but
# a second price after it is.
_UNIT_PRICE_RE = re.compile(r"^\D*/\s*(?:kg|кг)\s*\d+[,.]\d{2}\s*[A-ZА-Я]?$", re.IGNORECASE)
# A line total at the end of the description line, optionally followed by the
# single-letter tax type, e.g. "БИСКВИТИ КАКАО    5,28 B".  A deposit return
# prints a negative total.
_TRAILING_TOTAL_RE = re.compile(r"(?<![\d,.])(-?\d+[,.]\d{2})\s*[A-ZА-Я]?\s*$")


def _span_classes(span: Tag) -> List[str]:
    classes = span.get("class") or []
    if isinstance(classes, str):
        return [classes]
    return list(classes)


def _normalize(text: str) -> str:
    """Collapse whitespace so printed text and attributes can be compared."""
    return " ".join(text.split())


def _shows_name(spans: List[Tag], description: str) -> bool:
    """Whether these spans of one printed line show the article name."""
    text = _normalize("".join(span.get_text() for span in spans))
    return _normalize(description) in text


def _article_key(span: Tag) -> Tuple[Optional[str], Optional[str]]:
    """What identifies the article a span belongs to."""
    return (span.get("data-art-id"), span.get("data-art-description"))


def _text_beside_name(span: Tag) -> str:
    """The text of a span without the article name it may start with.

    The name can itself look like a price ("Cola 1,25 L") or a calculation.
    """
    name = _normalize(span.get("data-art-description") or "")
    text = _normalize(span.get_text())
    return text[len(name):].strip() if text.startswith(name) else text


def _bold_total(span: Tag) -> Optional[str]:
    """The total in a css_bold span of its own (German layout)."""
    if "css_bold" not in _span_classes(span):
        return None
    match = _BARE_PRICE_RE.search(_text_beside_name(span))
    return match.group(1).replace(".", ",") if match else None


def _trailing_total(span: Tag) -> Optional[str]:
    """The total that trails the description text (Bulgarian layout)."""
    text = _text_beside_name(span)
    if _UNIT_PRICE_RE.search(text):
        return None
    # Only a price printed after a calculation can be the total
    match = _TRAILING_TOTAL_RE.search(_CALCULATION_RE.split(text)[-1])
    return match.group(1).replace(".", ",") if match else None


def _span_line_totals(spans: List[Tag]) -> List[Optional[str]]:
    """The printed line total carried by each of these spans of one article.

    Where one of them has a bold total, a trailing price on another is a unit
    price.  Other articles on the receipt do not matter for that.
    """
    totals = [_bold_total(span) for span in spans]
    if any(total is not None for total in totals):
        return totals
    return [_trailing_total(span) for span in spans]


def _extract_line_total(spans: List[Tag]) -> Optional[str]:
    """Find the printed total for an article, as it appears on the receipt.

    The printed amount must be preferred over ``quantity * unit_price``:
    weighed items are rounded per line by the till, so e.g. 2,398 kg at 0,99
    prints as 2,37 while the multiplication gives 2,374.  Summing recomputed
    values drifts away from the receipt total by a cent or more.
    """
    totals = _span_line_totals(spans)
    return next((total for total in totals if total is not None), None)


def _extract_precise_quantity(spans: List[Tag], art_quantity: str) -> str:
    """Recover full weight precision for kg items from the visible text.

    The data-art-quantity attribute is truncated to 1 decimal by Lidl's
    server, while the visible receipt text has full precision.  Two known
    formats: "0,248 kg" / "0,248 кг" and "0,248 x 3,55" (Lidl Bulgaria).
    """
    api_decimal = re.search(r"[,\.](\d+)", art_quantity)
    if api_decimal and len(api_decimal.group(1)) >= 3:
        return art_quantity  # API already precise

    for span in spans:
        span_text = span.get_text()
        weight_match = re.search(
            r"(\d+[,\.]\d{2,})\s*(?:kg|кг|КГ)", span_text
        ) or re.search(r"(\d+[,\.]\d{2,})\s*x\s*\d", span_text)
        if not weight_match:
            continue

        text_qty_str = weight_match.group(1)
        text_val = to_float(text_qty_str)
        api_val = to_float(art_quantity)
        if text_val is None:
            return text_qty_str
        if api_val is not None and abs(text_val - api_val) >= 0.1:
            print(
                f"Warnung: Sichtbarer Text-Gewichtswert '{text_qty_str}' "
                f"weicht erheblich vom API-Wert '{art_quantity}' ab "
                f"— API-Wert wird verwendet"
            )
            return art_quantity
        return text_qty_str

    return art_quantity


def _determine_unit(spans: List[Tag], art_quantity: str) -> str:
    """Decide whether an item is sold by weight or by the piece.

    Primary signal: a non-integer quantity (e.g. "0,7") means priced per kg.
    Whole-number quantities with a trailing ",0" (e.g. "2,0" for 2 pieces)
    must remain stk.
    """
    qty_float = to_float(art_quantity)
    if qty_float is not None and qty_float != int(qty_float):
        return "kg"

    for span in spans:
        span_text = span.get_text()
        if "kg" in span_text or "кг" in span_text or "КГ" in span_text:
            return "kg"

    return "stk"


def _group_spans_into_blocks(spans: List[Tag]) -> List[List[Tag]]:
    """
    Group article spans that carry no line id into one span list per item.

    A line's spans are contiguous, so a *block* of consecutive spans sharing
    the same article id and description is one item -- but the same article
    appearing again further down the receipt (a second bottle, a second
    weighing of loose fruit) starts a new block and stays a separate item.
    A printed line ends with its total, so the same article right after a
    total is a new line too (scanned twice in a row) -- unless the total is
    bold and the item began with its name: then the weight line follows the
    total ("0,340 kg x 1,29 EUR/kg").  Otherwise a weight line comes before
    its name, so it starts the next item.
    """
    groups: List[List[Tag]] = []
    for (_, name), same_article in groupby(spans, key=_article_key):
        article_spans = list(same_article)
        totals = _span_line_totals(article_spans)
        has_bold_total = any(_bold_total(span) is not None for span in article_spans)
        block: List[Tag] = []
        block_has_total = False
        for span, total in zip(article_spans, totals):
            is_trailing_detail = (
                has_bold_total
                and total is None
                and not _shows_name([span], name)
                and _shows_name(block[:1], name)
            )
            if not block or (block_has_total and not is_trailing_detail):
                block = []
                groups.append(block)
                block_has_total = False
            block.append(span)
            block_has_total = block_has_total or total is not None
    return groups


def _split_run(run: List[List[Tag]], description: str) -> List[List[Tag]]:
    """
    Split consecutive lines of the same article into one span list per item.

    A line that shows the article name starts an item. Other lines, such as
    the weight line of a kg article ("0,340 kg x 1,29 EUR/kg"), belong to
    that item: in German receipts they follow the name line, in Bulgarian
    receipts ("0,248 x 3,55") they come before it.
    """
    if sum(_shows_name(line, description) for line in run) <= 1:
        return [[span for line in run for span in line]]

    details_first = not _shows_name(run[0], description)
    groups: List[List[Tag]] = []
    pending: List[Tag] = []
    for line in run:
        if _shows_name(line, description):
            groups.append(pending + line)
            pending = []
        elif groups and not details_first:
            groups[-1].extend(line)
        else:
            pending.extend(line)
    if pending:
        groups[-1].extend(pending)
    return groups


def _group_spans_into_items(article_spans: List[Tag]) -> List[List[Tag]]:
    """
    Group the article spans of a receipt into one span list per purchased item.

    Every printed line has its own id (purchase_list_line_N). The same
    article can be on several lines, e.g. "Spaghetti 0,79 x 2" followed by
    "Spaghetti 0,79", or "Pfand 0,25" twice. Each of those lines is a
    purchase of its own and must not be merged.

    Without line ids, contiguous spans of an article form one item, and a
    printed line total ends it (see _group_spans_into_blocks).
    """
    spans = [
        span
        for span in article_spans
        if span.get("data-art-id") and span.get("data-art-description")
    ]

    if not any(span.get("id") for span in spans):
        return _group_spans_into_blocks(spans)

    # Printed lines in receipt order: (article, [spans])
    lines: List[Any] = []
    for span in spans:
        if lines and lines[-1][0] == _article_key(span) and lines[-1][1][-1].get("id") == span.get("id"):
            lines[-1][1].append(span)
        else:
            lines.append((_article_key(span), [span]))

    # Consecutive lines of the same article form a run, which may hold several items
    groups: List[List[Tag]] = []
    run: List[List[Tag]] = []
    for index, (article, line) in enumerate(lines):
        run.append(line)
        is_last = index == len(lines) - 1
        if is_last or lines[index + 1][0] != article:
            groups.extend(_split_run(run, article[1]))
            run = []
    return groups


def find_purchase_list(soup: BeautifulSoup) -> Tag:
    """The part of the receipt that lists the purchased items.

    Only discounts printed here are line discounts: one in the summary or the
    footer must not land on the last article.
    """
    return soup.find("span", class_="purchase_list") or soup


def extract_receipt_items_from_html(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    """Extract items with their per-line discounts."""
    return extract_items_and_spans(soup)[0]


def extract_items_and_spans(
    soup: BeautifulSoup,
) -> Tuple[List[Dict[str, Any]], List[Tag]]:
    """Extract items, and the article spans that they were made from.

    An article line without an id, description or unit price makes no item,
    so its spans are not among those returned.

    Discounts are printed immediately after the article they reduce, so the
    spans are walked in document order and each discount group is attributed
    to the most recent article.
    """
    items: List[Dict[str, Any]] = []
    item_spans: List[Tag] = []
    try:
        relevant_spans = [
            span
            for span in find_purchase_list(soup).find_all("span")
            if {"article", "discount"} & set(_span_classes(span))
        ]

        if not any("article" in _span_classes(s) for s in relevant_spans):
            print("Keine Artikel-Spans gefunden")
            return items, item_spans

        # Each printed receipt line is one item (see _group_spans_into_items).
        groups = _group_spans_into_items(
            [s for s in relevant_spans if "article" in _span_classes(s)]
        )
        group_of = {id(span): index for index, group in enumerate(groups) for span in group}
        discounts_by_group: Dict[int, List[Dict[str, Any]]] = {}

        current_group: Optional[int] = None
        pending_discount: List[Tag] = []
        pending_promotion: Optional[str] = None

        def flush_discount() -> None:
            """Finish the discounts being accumulated, if any."""
            nonlocal pending_discount, pending_promotion
            for discount_spans in split_discount_spans(pending_discount):
                discount = parse_discount_group(discount_spans)
                if discount and current_group is not None:
                    discounts_by_group.setdefault(current_group, []).append(discount)
                elif discount:
                    print(
                        f"Warnung: Rabatt {discount['amount']} vor dem ersten "
                        f"Artikel kann keinem Artikel zugeordnet werden"
                    )
            pending_discount = []
            pending_promotion = None

        for span in relevant_spans:
            if "discount" in _span_classes(span):
                promotion_id = span.get("data-promotion-id") or ""
                # A new promotion id starts a new discount group.
                if pending_discount and promotion_id != pending_promotion:
                    flush_discount()
                pending_promotion = promotion_id
                pending_discount.append(span)
                continue

            # An article span ends any discount group being accumulated, and
            # the discounts that follow belong to its item.
            flush_discount()
            if id(span) in group_of:
                current_group = group_of[id(span)]

        flush_discount()

        for group_index, spans in enumerate(groups):
            try:
                main_span = spans[0]

                art_description = main_span.get("data-art-description", "")
                art_quantity = main_span.get("data-art-quantity", "1")
                unit_price = main_span.get("data-unit-price", "")

                if not art_description or not unit_price:
                    continue

                unit = _determine_unit(spans, art_quantity)
                if unit == "kg":
                    art_quantity = _extract_precise_quantity(spans, art_quantity)

                line_total = _extract_line_total(spans)
                if line_total is None:
                    # Fall back to recomputing from quantity and unit price.
                    qty = to_float(art_quantity, 1.0)
                    price = to_float(unit_price, 0.0)
                    computed = round(qty * price, 2)
                    # Returns (e.g. "RETOURE Sodaw." -14,00 x -1) have a
                    # negative price and a negative quantity, but must
                    # lower the total
                    if qty < 0 or price < 0:
                        computed = -abs(computed)
                    line_total = to_str(computed)

                discounts = discounts_by_group.get(group_index, [])
                discount_sum = sum(
                    to_float(d["amount"], 0.0) or 0.0 for d in discounts
                )

                gross = to_float(line_total, 0.0) or 0.0
                item: Dict[str, Any] = {
                    # Lidl's article number: identifies a product across
                    # receipts, even when its printed name differs
                    "art_id": main_span.get("data-art-id"),
                    "name": art_description,
                    "price": unit_price,
                    "quantity": art_quantity,
                    "unit": unit,
                    "line_total": line_total,
                    "discounts": discounts,
                    "discount_total": to_str(discount_sum) if discounts else None,
                    "net_total": to_str(round(gross - discount_sum, 2)),
                }

                tax_type = main_span.get("data-tax-type")
                if tax_type:
                    item["tax_type"] = tax_type

                items.append(item)
                item_spans.extend(spans)

            except Exception as e:
                print(f"Fehler beim Extrahieren eines Artikels: {e}")

    except Exception as e:
        print(f"Artikel nicht gefunden: {e}")

    return items, item_spans
